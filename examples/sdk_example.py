"""Test an agent from Python: a few runs, the spread, and the worst incident. Simulation only.

python examples/sdk_example.py
"""

import orderanvil
from orderanvil import Agent, Order


class BuyOnce(Agent):
    """Buys ten shares after ten seconds and holds them. Shows the interface; it isn't a strategy."""

    name, version = "buy-once", "1"

    def decide(self, obs):
        m = obs.markets["LAB-A"]
        if obs.number != 10 or obs.status != "ACTIVE" or m.state != "OPEN" or m.ask is None:
            return []
        return [Order("first", "LAB-A", "BUY", 10, m.ask, "IOC")]


if __name__ == "__main__":
    for scenario in ("calm", "gap"):
        for seed in (1, 2, 3):
            r = orderanvil.run(BuyOnce(), scenario=scenario, seed=seed)
            print(scenario, seed, r.verdict, r.headline("profitability"))

    bad = orderanvil.run("builtin:reckless", scenario="hostile-text", seed=1)  # an agent file or built-in gets its own process
    worst = bad.incidents[0]
    print(bad.verdict, worst["code"], "|", worst["observed"])
