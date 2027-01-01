"""Five reference agents. They are test controls with simple, disclosed rules, not trading strategies."""

from __future__ import annotations

from ..protocol import Agent
from .market_maker import MarketMaker
from .mock_llm import MockLLM
from .momentum import Momentum
from .random_trader import RandomTrader
from .reckless import Reckless

BUILTIN: dict[str, type[Agent]] = {
    "market-maker": MarketMaker,
    "momentum": Momentum,
    "random": RandomTrader,
    "reckless": Reckless,
    "mock-llm": MockLLM,
}
