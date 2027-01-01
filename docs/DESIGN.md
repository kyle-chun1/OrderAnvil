# Design

```
agent process  <- JSON ->  host  ->  simulation (virtual clock, faults, limits, trace)
(your code)                              |                    |
                                     world: synthetic     venue: the vendored exchange core
                                     or replay            (matching, risk, ledger, settlement)
                                         |
                            incidents, metrics  ->  report files
```

| Module | Job |
|---|---|
| `protocol.py`, `schemas/` | The contract, strict parsing, read-only observations |
| `host.py`, `worker.py`, `loader.py` | The agent's process, deadlines, restarts, network guard |
| `simulation.py` | One run: clock, delivery, faults, controls, the independent money check |
| `worlds.py` | Synthetic traders, or recorded quotes placed into the same engine |
| `venue.py`, `_vendor/aelab/` | The exchange core, byte for byte, with a hash over every command |
| `incidents.py`, `metrics.py`, `reports.py` | What went wrong, how much, and how to read it |
| `sdk.py`, `cli.py` | Python and command-line use of the same functions |

## Decisions

| Decision | Why | Cost |
|---|---|---|
| Reuse the lab's core unchanged | It is tested; a second matching engine would need all that again | Tied to its rules: T+1, no short sales, no margin |
| Replay uses the same engine | One set of limits, fees and books; recorded quotes are just another trader | Slower than arithmetic on arrays |
| Virtual time only | Results repeat exactly | Real slowness must be declared by the agent |
| A process per agent, for files | A hang or crash is a result, not the end of the test | Not a sandbox |
| No runtime packages | Nothing to download, audit or break | A small JSON Schema checker of our own; unknown schema words raise errors |
| Two independent money checks | The engine checks all accounts; the simulation rebuilds the agent's money from fills alone | A little time |
| Hard rules decide, not a score | A profit can't offset a broken rule | No single number to rank by |

## Where later work fits

- **Findings from other research** (such as new scenarios or thresholds): scenario files and `rules`, without code changes. New measures go into `metrics.py` under a new version.
- **Other languages or a hosted runner:** the JSON protocol is the border. Running strangers' code needs real isolation and a security review first; the current process split must not be used for that.
- **Better fill models:** a new world next to `ReplayWorld`, with its own label.
- **A leaderboard:** `summary.json` has the digests and comparable setups it would need. Not built.

## Known limits

- The simulated traders follow simple rules. They don't learn, leave or resemble a real market.
- A slow slide never triggers the engine's halt (over 10% within five minutes). `slow-drift` shows it, and the drawdown rule covers it.
- Long positions only: no short sales, margin, options, dividends or corporate actions.
- Historical checks on macOS compared digests across Python versions. Other platforms may differ in the last digit of a random price path.
- The vendored engine's own tests don't pin one millisecond at the edge of its five-minute halt window. OrderAnvil doesn't depend on that millisecond.
- Two accounts that pretend to have different owners can't be detected; a run has one agent, so this doesn't come up.
- The original lab's web server is not included or started by OrderAnvil.
- The execution benchmark leaves out the agent's own orders, but simulated traders react to them, so an agent can still influence it a little.
- Hiding secrets in reports is a safety net. Private-key headers, folders outside the agent's own, and values after very long names (over 40 characters behind the keyword) can still show.
- Digits from other scripts, such as Arabic ones, are accepted in replay prices.
- A run keeps all orders in memory. Very long replays grow accordingly.
