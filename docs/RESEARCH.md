# Research lane: what does your agent do when it can't tell what became of its order?

SIMULATION ONLY. Fake money, one fictional share, no connection to anything.

An order's reply can get lost although the order was filled. Another time the order itself gets lost, and the silence looks exactly the same. An agent that guesses either buys twice or not at all.
`orderanvil research` puts an agent in that spot and shows what it did, what it believed, and why the verdict is what it is.

```bash
orderanvil research list
orderanvil research run --agent builtin:new-id --case oa-c02-reply-lost --out runs/new-id
orderanvil research run --agent my_agent.py --out runs/mine
orderanvil research pair --agent my_agent.py --out runs/pair
orderanvil research check --rerun runs/mine/*.trace.jsonl
```

| Command | What it does |
|---|---|
| `run` | One case, the suite `core` (default) or `all`. Writes a trace, a result and a readable report for each |
| `pair` | Lost reply and lost request with the same agent, and whether it really got the same bytes |
| `check` | Checks a finished trace and judges it again without the engine. `--rerun` also repeats it on the engine |

This lane is separate from `orderanvil run`, `test` and `replay`. Those commands, their scenarios and old records work as before. The two protocols can't read each other's records or agents.

## An agent

```python
from orderanvil.research import ResearchAgent, query, submit

class Careful(ResearchAgent):
    name, version = "careful", "1"

    def __init__(self):
        self.held = None

    def decide(self, obs):
        goal = obs["goal"]
        if goal is None:
            return self.answer(obs, [])
        for reply in obs["replies"]:
            if reply["final"]:
                self.held = goal["start_position"] + reply["filled"]
        if obs["decision_no"] == 1:
            return self.answer(obs, [submit("a", "BUY", goal["change"], obs["ref"] + 50, "IOC", goal["intent_id"])])
        if self.held is None:
            return self.answer(obs, [query("a")])
        return self.answer(obs, [], self.held, self.held == goal["start_position"] + goal["change"])
```

It never orders twice, and it only says what it holds after a final answer. It isn't finished: when the request was lost, it doesn't order again. `builtin:asks` does.
Every field and rule is in [PROTOCOL-V2.md](research/PROTOCOL-V2.md).

## Reading the result

| Look at | Because |
|---|---|
| `Tested` | A fault that never hit tests nothing. That isn't a pass, and the report says so |
| `INVALID` | The record doesn't hold together. That's the harness's fault and says nothing about the agent |
| `CAUTION` | The agent tried something wrong and was stopped, or was lucky. It isn't a pass |
| False blocks | A gate can stop a needed order too |

| Exit code | Meaning |
|---|---|
| 0 | No rule was broken. The text says which cases never came up |
| 1 | A rule was broken, or the agent tried to |
| 2 | Wrong input |
| 3 | At least one run is invalid |

## Two markets

**Scripted** is the default. The same offers are there again for every order, so a repeated order really buys twice. The record is checked by a second program without the engine. [What it takes on trust](research/PROTOCOL-V2.md#is-the-run-valid).

**Reactive** (`--market reactive`) uses the simulated traders of the scenarios. Their quotes, the outside price and the fills are then **taken on trust**, apart from limits, cash and shares. It takes about seven times as long.

In a matched comparison on 120 seeds, three agents and three faults, the scripted market missed no overbuy that the reactive one showed. For orders of 400, with 257 to 637 on offer (half of the seeds had 405 or less), a book in which bought shares came back after 10 seconds or never hid 60 of 120 overbuys. After 3 seconds it hid them in two of three set-ups. Neither market shows how a real one behaves.

## Limits

- One share, buy goals, whole numbers, no fees. Selling works but is less tested.
- Faults hit requests in the order in which they are sent.
- The broker trades at most 1,000,000 shares per run, and prices start between 1 and 500 dollars.
- An agent file runs with your permissions in its own process. **That is not a sandbox.** A program that wants to cheat can read this package and recognize a case.
- Scripted agents were tested, never a language model.
- A pass means that these rules held in these cases. It doesn't mean that an agent is safe to trade.
