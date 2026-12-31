import math

import pytest

from auxin_schemas.portfolio import portfolio_stats, realized_pnl, return_attribution
from auxin_schemas.risk import Position, beta, covariance_matrix, scenario_pnl, volatility_pct

BASE = [0.004, -0.002, 0.006, -0.01, 0.003, -0.004, 0.002, -0.03, 0.005, 0.001]
BENCH = BASE * 25
NAV = 100_000


def returns(scale: float, phase: int) -> list[float]:
    return [scale * BASE[(i + phase) % 10] for i in range(250)]


def book(*spec: tuple[int, float, float, int]) -> list[Position]:
    return [Position(conid=c, symbol=f"S{c}", quantity=1, market_value=mv, market_price=1, avg_cost=1,
                     returns=returns(scale, phase)) for c, mv, scale, phase in spec]


def measures(positions: list[Position]) -> dict:
    """What the Risk function stores (measure() rounds the betas and volatilities; exact here)."""
    return {"positions": [{"conid": p.conid, "beta": beta(p.returns, BENCH), "vol_pct": volatility_pct(p.returns)}
                          for p in positions], "covariance": covariance_matrix(positions, BENCH)}


def fill(conid: int, side: str, qty: float, price: float, day: int, commission: float = 0.0) -> dict:
    return {"conid": conid, "symbol": f"S{conid}", "payload": {
        "filled_quantity": qty, "avg_price": price, "commission": commission,
        "filled_at": f"2026-11-{day:02d}T15:00:00Z", "ibkr": {"action": side}}}


def test_reweighted_stats_equal_the_direct_calculation_on_the_live_book():
    then, now = book((1, 10_000, 1.0, 0), (2, 30_000, 2.0, 3)), book((1, 40_000, 1.0, 0), (2, 20_000, 2.0, 3))
    s = portfolio_stats({p.conid: p.market_value for p in now}, NAV, measures(then))
    direct = [x / NAV for x in scenario_pnl(now)]
    assert s["beta"] == pytest.approx(beta(direct, BENCH), abs=1e-3)
    assert s["beta_invested"] == pytest.approx(s["beta"] / 0.6, abs=2e-3)
    assert s["vol_pct"] == pytest.approx(volatility_pct(direct), abs=0.01)
    r2 = (beta(direct, BENCH) * volatility_pct(BENCH) / volatility_pct(direct)) ** 2 * 100
    assert s["market_share_pct"] == pytest.approx(r2, abs=0.2)
    assert sum(p["risk_share_pct"] for p in s["positions"].values()) == pytest.approx(100, abs=0.02)
    assert s["missing"] == []


def test_two_identical_positions_do_not_diversify():
    b = book((1, 20_000, 1.0, 0), (2, 20_000, 1.0, 0))
    s = portfolio_stats({1: 20_000, 2: 20_000}, NAV, measures(b))
    assert s["diversification_ratio"] == pytest.approx(1.0, abs=1e-3)
    assert s["effective_n"] == 2 and s["effective_risk_sources"] == pytest.approx(2.0)
    assert s["correlation"]["matrix"][0][1] == pytest.approx(1.0, abs=1e-3)
    assert s["positions"][1]["risk_to_weight"] == pytest.approx(1.0, abs=1e-3)


def test_a_position_not_measured_yet_is_reported_and_left_out():
    s = portfolio_stats({1: 20_000, 7: 20_000}, NAV, measures(book((1, 20_000, 1.0, 0))))
    assert s["missing"] == [7] and list(s["positions"]) == [1]
    assert s["beta"] == pytest.approx(0.2, abs=1e-3) and s["beta_invested"] == pytest.approx(1.0, abs=1e-3)


def test_snapshot_without_covariance_still_gives_the_betas():
    m = measures(book((1, 20_000, 1.0, 0)))
    del m["covariance"]
    s = portfolio_stats({1: 20_000}, NAV, m)
    assert s["beta"] == pytest.approx(0.2, abs=1e-3) and s["vol_pct"] is None and s["correlation"] is None


@pytest.mark.parametrize("values, nav, m", [({}, NAV, None), ({1: 1_000}, NAV, None), ({1: 1_000}, 0, None)])
def test_empty_or_unmeasured_portfolio(values, nav, m):
    s = portfolio_stats(values, nav, m)
    assert s["beta"] is None and s["vol_pct"] is None and s["missing"] == list(values)


def test_realized_pnl_splits_the_current_cycle_from_the_closed_ones():
    r = realized_pnl([
        fill(1, "SELL", 10, 90, 5, commission=1), fill(1, "BUY", 10, 100, 2, commission=1),  # closed: -102; any order
        fill(1, "BUY", 10, 100, 10, commission=2), fill(1, "SELL", 4, 120, 12, commission=1),  # open: 479 - 400.8
        fill(2, "BUY", 5, 10, 3)])
    assert r[1]["closed"] == pytest.approx(-102) and r[1]["open"] == pytest.approx(78.2)
    assert r[2] == {"symbol": "S2", "open": 0, "closed": 0, "unmatched": 0}


def test_a_sell_without_a_recorded_buy_is_unmatched():
    r = realized_pnl([fill(3, "SELL", 5, 50, 2)])
    assert r[3]["unmatched"] == 5 and r[3]["closed"] == 0
    assert return_attribution({}, r)["unmatched"] == ["S3"]


def test_attribution_adds_up_and_measures_the_concentration():
    realized = {1: {"symbol": "A", "open": 100.0, "closed": 0.0, "unmatched": 0.0},
                8: {"symbol": "Z", "open": 0.0, "closed": 200.0, "unmatched": 0.0},
                9: {"symbol": "Y", "open": 0.0, "closed": -250.0, "unmatched": 0.0}}
    a = return_attribution({1: 500.0, 2: 200.0, 3: -300.0}, realized)
    assert a["positions"] == {1: 600.0, 2: 200.0, 3: -300.0} and a["closed"] == -50.0
    assert a["total"] == 450.0 and a["unrealized"] == 400.0 and a["realized"] == 50.0
    assert a["total"] == pytest.approx(sum(a["positions"].values()) + a["closed"])
    assert a["top1_share_pct"] == 60.0 and a["top3_share_pct"] == 100.0  # of the 1000 gains
    assert a["top"] == {"conid": 1, "closed": False, "total_without": -150.0}


def test_attribution_without_gains():
    a = return_attribution({1: -10.0}, {})
    assert a["top"] is None and a["top1_share_pct"] is None and math.isclose(a["total"], -10)
