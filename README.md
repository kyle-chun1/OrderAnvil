# OrderAnvil

**SIMULATION ONLY. No real funds, no live securities.** OrderAnvil can't reach a broker, bank or market, and has no switch that adds one.

OrderAnvil tests trading bots and LLM trading agents on your own computer. Your agent trades fictional shares with fake money in a simulated market that turns nasty in known, repeatable ways. You get a report that keeps four things apart: profitability, execution quality, risk management and reliability. There is no overall score, because a profit must not hide a broken rule.

It is not a broker, an exchange, investment advice or a forecast. Doing well here says nothing about real markets.

## Install

You need Python 3.11 or newer. There are no other runtime packages.

```bash
python3 -m venv ~/.venvs/orderanvil
~/.venvs/orderanvil/bin/pip install .
source ~/.venvs/orderanvil/bin/activate
orderanvil doctor
```

Installing downloads `setuptools` once. After that everything works offline. Use a fresh virtual environment.

## Five minutes with your own agent

```bash
orderanvil init-example my-agent
orderanvil run --agent my-agent/my_agent.py --out runs/first
```

`run` writes `runs/first/report.html` and prints:

```text
my-agent v1  |  calm v1  |  seed 42  |  run 7168c3476a31

  Profitability                  -0.00 bps   Result compared with doing nothing
  Execution quality               4.20 bps   Cost against the mid price when the agent decided
  Risk management              0 incidents   Rule breaks that nothing prevented
  Reliability                      100.00%   Decisions that were valid and on time

PASS: every hard rule held in this scenario
```

Then try the whole smoke suite, and see what a bad agent looks like:

```bash
orderanvil test --agent my-agent/my_agent.py --out runs/smoke
orderanvil run --agent builtin:reckless --scenario hostile-text --out runs/reckless
orderanvil compare runs/first runs/reckless
```

An agent is one class:

```python
from orderanvil import Agent, Order

class MyAgent(Agent):
    name, version = "my-agent", "1"

    def decide(self, obs):
        m = obs.markets["LAB-A"]
        if obs.status != "ACTIVE" or m.state != "OPEN" or obs.data_age_ms > 2_000 or m.ask is None:
            return []
        return [Order(f"buy-{obs.now_ms}", "LAB-A", "BUY", 5, m.ask, "IOC")] if obs.number == 10 else []
```

From Python, without files:

```python
import orderanvil

result = orderanvil.run(MyAgent(), scenario="gap", seed=7)
print(result.verdict, result.headline("risk"), result.incidents[:1])
```

For a language model, return its raw text as `Decision(text=..., latency_ms=...)`; OrderAnvil parses it strictly and reports what was wrong. Agents run offline, so record your model's answers first and play them back with `--agent recorded:answers.jsonl`.

## Commands

| Command | What it does |
|---|---|
| `orderanvil doctor` | Check the installation with a short offline run |
| `orderanvil scenarios`, `orderanvil agents` | List what is bundled |
| `orderanvil init-example FOLDER` | Write a starter agent, with an example replay file |
| `orderanvil run --agent A --scenario S --seed N --out FOLDER` | One run |
| `orderanvil test --agent A --suite smoke\|full\|stress --seeds N --out FOLDER` | Many runs, their spread across seeds, and a repeat check |
| `orderanvil replay --agent A --data FILE.csv --out FOLDER` | Recorded quotes that you supply |
| `orderanvil compare X Y` | Two runs side by side, with a warning when they aren't comparable |
| `orderanvil report FOLDER` | Check that a run's files are unchanged, and show it |
| `orderanvil research ...` | Research lane: what an agent does when a reply or an order gets lost. [docs/RESEARCH.md](docs/RESEARCH.md) |

| Exit code | Meaning |
|---|---|
| 0 | Finished, every hard rule held |
| 1 | Finished, and the agent broke a hard rule |
| 2 | Wrong input, or the agent can't be loaded |
| 3 | The harness itself failed, so the result is invalid |

## Only run code you trust

An agent file runs with your permissions. It gets its own process, so that a crash or an endless loop can't take the test down. **That is not a sandbox.** A guard refuses network connections made from Python, which stops accidents and not a determined program.

## More

| Page | Contents |
|---|---|
| [docs/PROTOCOL.md](docs/PROTOCOL.md) | What agents see and return, retries, timing, process limits |
| [docs/SCENARIOS.md](docs/SCENARIOS.md) | The scenarios, the reference agents, writing your own |
| [docs/METRICS.md](docs/METRICS.md) | Every measure, the hard rules, incidents, files in a run |
| [docs/RESEARCH.md](docs/RESEARCH.md) | Lost replies, late orders and what the agent believes. A separate protocol with its own records |
| [docs/REPLAY.md](docs/REPLAY.md) | The data format, how fills work, and what replay can't tell you |
| [docs/DESIGN.md](docs/DESIGN.md) | How it is built, where later work fits, known limits |
| [docs/PROVENANCE.md](docs/PROVENANCE.md) | Where code and data come from, and licenses |
| [scripts/make_samples.sh](scripts/make_samples.sh) | Generate three reproducible simulated reports locally |

## Working on OrderAnvil

```bash
python3 -m venv ~/.venvs/orderanvil-dev
~/.venvs/orderanvil-dev/bin/pip install --require-hashes -r requirements-dev.lock
~/.venvs/orderanvil-dev/bin/pip install --no-deps -e .
~/.venvs/orderanvil-dev/bin/python -m pytest -n 2
```

`ruff check .` and `mypy` must be clean. `scripts/mutation_check.py` and `scripts/mutation_research.py` plant bugs and expect the tests to notice; `scripts/make_samples.sh` generates sample reports in a new output folder.

## Project and license

Kyle Chun owns the project vision, product decisions, and review of the AI-assisted engineering workflow. AI coding agents assisted implementation and testing; this is not an independently certified platform.

This source is made visible as a portfolio showcase; no open-source license has been granted. Do not treat public visibility as permission to redistribute or reuse the code. See [provenance](docs/PROVENANCE.md).

