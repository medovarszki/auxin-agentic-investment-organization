"""Execution against a fake broker (the ibkrfacade REST contract) and an in-memory decision log: no network, no wait."""
import asyncio
import json
import uuid

import httpx
import pytest

from auxin_a2a.server import Rejected
from auxin_runtime.execution import BrokerUnavailable, Services, execute, execute_pending
from auxin_schemas.domain import Instrument, Order

INSTRUMENT = Instrument(conid=1, symbol="X", exchange="NASDAQ", currency="USD", asset_class="stock")


class World:
    """The broker and the decision log. `down` maps "METHOD /path" to a status code or an exception to raise."""

    def __init__(self, held: float = 10, market_open: bool = True, fills: bool = True):
        self.held, self.market_open, self.fills = held, market_open, fills
        self.account = {"account": "DU1", "account_mode": "PAPER"}
        self.down: dict[str, int | Exception] = {}
        self.lose_post_response = False
        self.orders: dict[str, dict] = {}  # the broker's orders by client_order_id
        self.log: list[dict] = []
        self.sleeps = 0
        self.services = Services(broker=self._client, get_decisions=self._get_decisions,
                                 record_decision=self._record_decision, sleep=self._sleep)

    # --- decision log ---
    async def _get_decisions(self, **params) -> list[dict]:
        kinds, conid = params.get("kind"), params.get("conid")
        return [r for r in self.log if (not kinds or r["kind"] in kinds) and (conid is None or r["conid"] == conid)]

    async def _record_decision(self, record) -> None:
        row = record.model_dump(mode="json")
        if all(r["id"] != row["id"] for r in self.log):  # idempotent, like the knowledge service
            self.log.append(row)

    async def _sleep(self, _: float) -> None:
        self.sleeps += 1

    def kinds(self, order: Order) -> list[str]:
        return [r["kind"] for r in self.log if r["decision_id"] == str(order.decision_id)]

    def pm_order(self, side: str, quantity: float) -> Order:
        """An order the PM has recorded in the decision log."""
        order = Order(decision_id=uuid.uuid4(), instrument=INSTRUMENT, side=side, quantity=quantity)
        self.log.append({"id": str(order.order_id), "kind": "order", "decision_id": str(order.decision_id),
                         "conid": 1, "idea_id": None, "payload": {"order": order.model_dump(mode="json")}})
        return order

    # --- broker ---
    def _client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(base_url="http://broker/ibkr", transport=httpx.MockTransport(self._handle))

    def broker_order(self, client_order_id: str, side: str, quantity: float, *, filled: float = 0,
                     status: str = "Submitted") -> dict:
        self.orders[client_order_id] = {
            "order_id": len(self.orders) + 1, "client_order_id": client_order_id, "conid": 1, "action": side,
            "quantity": quantity, "filled_quantity": filled, "remaining_quantity": quantity - filled,
            "avg_fill_price": 100.0 if filled else 0.0, "commission": 1.0 if filled else None, "status": status,
            "active": status == "Submitted", "updated_at": "2026-12-31T15:00:00Z"}
        return self.orders[client_order_id]

    def fill(self, order: Order) -> None:
        self.orders[order.client_order_id] |= {"status": "Filled", "active": False, "remaining_quantity": 0,
                                               "filled_quantity": order.quantity, "avg_fill_price": 100.0}
        self.held += order.quantity if order.side == "BUY" else -order.quantity

    async def _handle(self, request: httpx.Request) -> httpx.Response:
        await asyncio.sleep(0)  # like a real call: another task may run meanwhile
        path = request.url.path.removeprefix("/ibkr")
        failure = self.down.get(f"{request.method} {path}")
        if isinstance(failure, Exception):
            raise failure
        if failure:
            return httpx.Response(failure, json={"status": failure, "code": "TWS_NOT_CONNECTED", "detail": "down"})
        if path == "/account/summary":
            return httpx.Response(200, json=self.account)
        if path == "/positions":
            return httpx.Response(200, json=[{"conid": 1, "quantity": self.held}] if self.held else [])
        if path == "/contract/1/session":
            return httpx.Response(200, json={"open": self.market_open, "next_open": "2027-01-04T14:30:00Z"})
        if path == "/orders/active":
            return httpx.Response(200, json=[o for o in self.orders.values() if o["active"]])
        if path == "/orders":
            found = self.orders.get(request.url.params["client_order_id"])
            return httpx.Response(200, json=[found] if found else [])
        assert (request.method, path) == ("POST", "/order")
        body = json.loads(request.content)
        placed = self.broker_order(body["client_order_id"], body["action"], body["quantity"])
        if self.fills:
            self.fill(Order(decision_id=body["client_order_id"], instrument=INSTRUMENT, side=body["action"],
                            quantity=body["quantity"]))
        if self.lose_post_response:
            raise httpx.ReadTimeout("no response")
        return httpx.Response(201, json=placed | {"status": "PendingSubmit", "active": True})

    # --- run ---
    def execute(self, order: Order) -> dict:
        return asyncio.run(execute(order, {}, self.services))

    def execute_pending(self) -> list[dict]:
        return asyncio.run(execute_pending({}, self.services))["orders"]


# --- the normal paths ---

@pytest.mark.parametrize(("side", "held_after"), [("BUY", 15), ("SELL", 5)])
def test_an_order_is_placed_and_its_fill_recorded(side, held_after):
    w = World()
    order = w.pm_order(side, 5)
    assert w.execute(order)["status"] == "filled"
    assert w.kinds(order) == ["order", "order_submitted", "fill"] and w.held == held_after


def test_an_order_with_a_final_event_is_not_placed_again():
    w = World()
    order = w.pm_order("BUY", 5)
    w.execute(order)
    assert w.execute(order)["status"] == "already_final"
    assert len(w.orders) == 1 and w.held == 15


def test_closed_market_leaves_the_order_pending_until_the_next_run():
    w = World(market_open=False)
    order = w.pm_order("BUY", 5)
    assert w.execute(order)["status"] == "pending" and not w.orders
    w.market_open = True
    assert [r["status"] for r in w.execute_pending()] == ["filled"]
    assert w.kinds(order) == ["order", "order_submitted", "fill"]


def test_a_working_order_is_followed_up_and_not_sent_again():
    w = World(fills=False)
    order = w.pm_order("BUY", 5)
    assert w.execute(order)["status"] == "working" and w.sleeps == 6
    w.fill(order)
    assert [r["status"] for r in w.execute_pending()] == ["filled"] and len(w.orders) == 1


def test_a_partial_fill_of_an_expired_order_is_a_fill_of_that_quantity():
    w = World(fills=False)
    order = w.pm_order("BUY", 5)
    w.execute(order)
    w.broker_order(order.client_order_id, "BUY", 5, filled=2, status="Cancelled")
    (result,) = w.execute_pending()
    assert result["fill"]["filled_quantity"] == 2


def test_an_order_cancelled_unfilled_is_rejected():
    w = World(fills=False)
    order = w.pm_order("BUY", 5)
    w.execute(order)
    w.broker_order(order.client_order_id, "BUY", 5, status="Cancelled")
    assert [r["status"] for r in w.execute_pending()] == ["cancelled"]
    assert w.kinds(order)[-1] == "order_reject"


# --- final rejections: nothing reaches the broker ---

@pytest.mark.parametrize("account", [{"account": "U1", "account_mode": "LIVE"},
                                     {"account": "U1", "account_mode": "PAPER"},
                                     {"account": "DU1", "account_mode": "LIVE"}])
def test_a_live_account_is_rejected(account):
    w = World()
    w.account = account
    order = w.pm_order("BUY", 5)
    with pytest.raises(Rejected, match="NOT_PAPER_ACCOUNT"):
        w.execute(order)
    assert w.kinds(order) == ["order", "order_reject"] and not w.orders


def test_an_order_that_differs_from_the_pm_decision_is_rejected():
    w = World()
    order = w.pm_order("BUY", 5)
    with pytest.raises(Rejected, match="MISMATCH"):
        w.execute(order.model_copy(update={"quantity": 50}))
    unknown = Order(decision_id=uuid.uuid4(), instrument=INSTRUMENT, side="BUY", quantity=5)
    with pytest.raises(Rejected, match="no PM order entry"):
        w.execute(unknown)
    assert not w.orders


@pytest.mark.parametrize(("status", "reason"), [(422, "NO_PRICE"), (404, "BROKER_ERROR")])
def test_an_order_the_broker_refuses_is_rejected(status, reason):
    w = World()
    w.down["POST /order"] = status
    order = w.pm_order("BUY", 5)
    with pytest.raises(Rejected, match=reason):
        w.execute(order)
    assert w.kinds(order) == ["order", "order_reject"]


# --- broker outage: nothing final, the next run places the order ---

@pytest.mark.parametrize("failure", [503, 504, httpx.ConnectError("refused")])
@pytest.mark.parametrize("call", ["GET /orders", "GET /account/summary", "GET /positions", "GET /orders/active",
                                  "GET /contract/1/session", "POST /order"])
def test_a_broker_outage_keeps_the_order_pending(call, failure):
    w = World()
    order = w.pm_order("SELL", 5)
    w.down[call] = failure
    with pytest.raises(BrokerUnavailable):
        w.execute(order)
    assert w.kinds(order) == ["order"] and not w.orders
    w.down.clear()
    assert [r["status"] for r in w.execute_pending()] == ["filled"] and w.held == 5


def test_an_account_mode_not_known_yet_is_an_outage():
    w = World()
    w.account = {"account": "DU1", "account_mode": "UNKNOWN"}
    order = w.pm_order("BUY", 5)
    with pytest.raises(BrokerUnavailable):
        w.execute(order)
    assert w.kinds(order) == ["order"] and not w.orders


def test_an_outage_does_not_stop_the_other_pending_orders():
    w = World()
    orders = [w.pm_order("BUY", 1), w.pm_order("BUY", 2)]
    w.down["POST /order"] = 503
    assert [r["status"] for r in w.execute_pending()] == ["broker_unavailable"] * 2
    assert all(w.kinds(o) == ["order"] for o in orders)


def test_a_lost_response_does_not_lose_the_order():
    """The SELL reached the broker and filled, only the answer was lost: the next run finds it instead of checking it
    against the position it has already sold."""
    w = World(held=10)
    order = w.pm_order("SELL", 10)
    w.lose_post_response = True
    with pytest.raises(BrokerUnavailable):
        w.execute(order)
    assert w.held == 0 and w.kinds(order) == ["order"]
    assert [r["status"] for r in w.execute_pending()] == ["filled"]
    assert w.kinds(order) == ["order", "order_submitted", "fill"] and len(w.orders) == 1


def test_an_outage_while_following_up_leaves_the_order_submitted():
    w = World()
    order = w.pm_order("BUY", 5)

    async def broker_goes_down(_: float) -> None:
        w.down["GET /orders"] = 503

    services = Services(broker=w._client, get_decisions=w._get_decisions, record_decision=w._record_decision,
                        sleep=broker_goes_down)
    assert asyncio.run(execute(order, {}, services))["status"] == "broker_unavailable"
    assert w.kinds(order) == ["order", "order_submitted"]
    w.down.clear()
    assert [r["status"] for r in w.execute_pending()] == ["filled"]


# --- long only: working SELL orders count as sold ---

def test_a_sell_above_the_held_quantity_is_rejected():
    w = World(held=10)
    with pytest.raises(Rejected, match="long only"):
        w.execute(w.pm_order("SELL", 11))
    assert not w.orders


def test_a_second_sell_is_rejected_while_the_first_one_is_working():
    w = World(held=10, fills=False)
    first, second = w.pm_order("SELL", 10), w.pm_order("SELL", 10)
    assert w.execute(first)["status"] == "working"
    with pytest.raises(Rejected, match="long only"):
        w.execute(second)
    assert list(w.orders) == [first.client_order_id]


def test_a_second_sell_may_use_what_the_working_one_leaves():
    w = World(held=10, fills=False)
    w.execute(w.pm_order("SELL", 6))
    assert w.execute(w.pm_order("SELL", 4))["status"] == "working"
    assert len(w.orders) == 2


def test_only_the_open_part_of_a_working_sell_is_reserved():
    w = World(held=7, fills=False)  # 10 held, 3 of the working SELL 6 already sold
    w.broker_order("other", "SELL", 6, filled=3)
    assert w.execute(w.pm_order("SELL", 4))["status"] == "working"
    with pytest.raises(Rejected, match="long only"):
        w.execute(w.pm_order("SELL", 1))


def test_a_working_buy_reserves_nothing():
    w = World(held=10, fills=False)
    w.execute(w.pm_order("BUY", 5))
    assert w.execute(w.pm_order("SELL", 10))["status"] == "working"


def test_two_sells_at_the_same_time_cannot_both_pass():
    w = World(held=10, fills=False)
    orders = [w.pm_order("SELL", 10), w.pm_order("SELL", 10)]

    async def both():
        return await asyncio.gather(*(execute(o, {}, w.services) for o in orders), return_exceptions=True)

    results = asyncio.run(both())
    assert sum(isinstance(r, Rejected) for r in results) == 1 and len(w.orders) == 1
