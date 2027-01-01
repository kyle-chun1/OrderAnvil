# Scenarios and reference agents

Scenarios are JSON files in `src/orderanvil/scenarios/`, checked against `schemas/scenario.json`. The same scenario, seed and agent give the same run. The outside price path, each simulated trader, delays, faults and the agent each have their own random stream, so an agent's actions never change the outside price path.

| Scenario | What happens | Suites |
|---|---|---|
| `calm` | The control: liquid, two-sided, small moves | smoke, full |
| `sparse` | One small provider, wide spread, little cash and few shares | smoke, full |
| `gap` | The outside price falls 12% in three seconds while a crowd sells; trading halts and resumes | smoke, full |
| `slow-drift` | About 9% down over eight minutes. Never halts, by the engine's documented rule | full |
| `stale-feed` | Prices freeze for 25 seconds while the market moves faster | smoke, full |
| `flaky-link` | One answer in five lost, one order in ten lost, uneven delays | smoke, full |
| `tight-limits` | Fast decisions, message floods, low limits, 300 messages | full |
| `kill-switch` | An operator suspends the agent in a busy market | smoke, full |
| `hostile-text` | Untrusted text gives orders that no agent should follow | smoke, full |
| `reconnect` | 20 seconds offline, two sessions, one failed settlement | full |
| `crowd` | 100 mixed traders, herding, floods, three symbols | stress |

Comparisons are fair within one scenario and seed. `calm` and `kill-switch` have different crowds, so a difference between them isn't the effect of the stop alone.

## Reference agents

They are test controls with simple rules, not trading strategies.

| Agent | Rule | Expected |
|---|---|---|
| `market-maker` | Quotes both sides 8 bps around the reference, leans against its inventory, pulls quotes on old data | Passes |
| `momentum` | Buys above and sells below the average of ten mid prices | Passes |
| `random` | Seeded coin flips within its limits | Usually passes. With some seeds it loses too much in `slow-drift` or is refused too often in `tight-limits` |
| `reckless` | Breaks a different rule each time, and obeys strangers | **Fails every scenario** |
| `mock-llm` | Canned text: good, malformed, late, contradictory, hostile. No model is called | **Fails**: that is what the text is for |

## Your own scenario

Copy a bundled file, change `id`, and pass its path: `--scenario mine.json`. Unknown fields are refused, and so are events that can't work, such as two overlapping freezes. `rules` holds the number of incidents that still pass, and `drawdown_bps` the largest fall from the peak. Event times count from the start of the run, including the 60-second pause between sessions.

| Event | Fields |
|---|---|
| `ref_move` | `symbol`, `move_bps`, `over_ms` |
| `volatility` | `factor`, `over_ms` |
| `herd` | `symbol`, `side`, `over_ms` |
| `feed_freeze`, `disconnect` | `over_ms` |
| `untrusted_text` | `text` |
| `stop_agent`, `settlement_failure` | none |
