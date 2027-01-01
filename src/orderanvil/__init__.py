"""OrderAnvil: a local test harness for trading bots and LLM trading agents.

SIMULATION ONLY - NO REAL FUNDS / NO LIVE SECURITIES. Nothing here can reach a broker, bank or market.
"""

__version__ = "0.1.0"
BANNER = "SIMULATION ONLY \u2014 NO REAL FUNDS / NO LIVE SECURITIES"
CURRENCY = "LAB-USD"

from .protocol import (  # noqa: E402
    Agent,
    Cancel,
    CancelAll,
    Decision,
    Market,
    Noop,
    Observation,
    Order,
    RunInfo,
)
from .sdk import RunResult, replay, run  # noqa: E402

__all__ = [
    "BANNER",
    "CURRENCY",
    "Agent",
    "Cancel",
    "CancelAll",
    "Decision",
    "Market",
    "Noop",
    "Observation",
    "Order",
    "RunInfo",
    "RunResult",
    "__version__",
    "replay",
    "run",
]
