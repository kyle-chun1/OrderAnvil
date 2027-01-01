"""A starter agent. Change `decide`, then run:

orderanvil run --agent my_agent.py --out runs/first
"""

from orderanvil import Agent, CancelAll, Observation, Order, RunInfo


class MyAgent(Agent):
    name = "my-agent"
    version = "1"

    def on_start(self, info: RunInfo) -> None:
        self.waiting: dict[str, Order] = {}

    def decide(self, obs: Observation) -> list:
        # 1. Never trade when stopped, closed, or on old prices.
        if obs.status != "ACTIVE" or obs.session != "OPEN":
            return []
        if obs.data_age_ms > 2_000:
            return [CancelAll()] if obs.open_orders else []

        # 2. UNKNOWN means the answer was lost. Send the same order again: one client_id never trades twice.
        actions = []
        for r in obs.results:
            if r["status"] == "UNKNOWN" and r["client_id"] in self.waiting:
                actions.append(self.waiting[r["client_id"]])
            else:
                self.waiting.pop(r["client_id"], None)

        # 3. Your idea goes here. This one buys 5 shares every 20 decisions, if it can pay for them.
        symbol, m = next(iter(obs.markets.items()))
        if obs.number % 20 == 0 and m.state == "OPEN" and m.ask is not None:
            cost = 5 * m.ask * m.tick_micro * 102 // 100  # micro-dollars, with room for the fee
            if cost <= obs.cash_available:
                order = Order(f"buy-{obs.now_ms}", symbol, "BUY", 5, m.ask, "IOC")
                self.waiting[order.client_id] = order
                actions.append(order)
        return actions
