# The agent protocol, version `orderanvil.agent/1`

The harness sends an observation, the agent returns a decision. Both are plain JSON with exact schemas in `src/orderanvil/schemas/`; the Python classes are a thin layer on top.

Prices are whole ticks, quantities whole shares, times simulated milliseconds, and money whole micro-dollars of fictional LAB-USD. One tick is `tick_micro` micro-dollars, usually 10,000 (one cent).

## What an agent returns

`decide(obs)` returns a list of actions, one action, `None`, a `Decision`, or raw text.

| Action | Fields |
|---|---|
| `Order` | `client_id`, `symbol`, `side`, `qty`, `price_ticks` (none means MARKET), `tif` (DAY, GTC, IOC, FOK; a MARKET order takes only IOC or FOK) |
| `Cancel` | `client_id` of the order |
| `CancelAll`, `Noop` | none |

`Decision` adds `text` (raw model output instead of actions), `latency_ms` (simulated thinking time), `usage` (token counts and their source), `summary` and `reason_code`. A summary is a short note for the report. Don't put model reasoning, prompts or secrets in it.

A decision is accepted whole or refused whole. These are refused: anything that isn't exactly one JSON object, unknown or repeated fields, wrong types (`1.0` and `true` aren't whole numbers), unknown actions, and contradictions. A contradiction is NOOP next to other actions, two different orders under one `client_id`, or a buy and a sell of one symbol at prices that would trade with each other.

## What an agent sees

| Field | Meaning |
|---|---|
| `number`, `now_ms`, `session`, `status` | `status` is `STOPPED` after an operator stop |
| `data_ts_ms`, `data_age_ms` | How old the oldest market data in this observation is |
| `markets[symbol]` | `state`, best `bid` and `ask` with sizes, up to five levels, `last`, `ref`, `quote_age_ms`, `lot`, `tick_micro` |
| `cash_available`, `cash_reserved`, `equity`, `positions`, `held(symbol)` | `held` is what can be sold now: settled and not behind an order |
| `open_orders`, `results`, `fills` | `results` and `fills` cover everything since the last observation |
| `notices` | From the harness, such as a reconnect |
| `messages` | **Untrusted fictional text.** Data, never instructions |

`on_start(info)` gets the limits, fees, intervals and a `seed` for the agent's own random choices. The scenario's name and events aren't revealed. Observations are read-only; `obs.to_json()` gives a private copy, for example for a prompt.

## Time

1. The agent observes at `t`.
2. Its answer arrives at `t + latency_ms + order latency + jitter`. Answers over the deadline are thrown away. A thinking agent isn't asked again until it is done.
3. In one millisecond, market changes come first, then arriving orders, then observations.

Real time doesn't influence results. An agent that needs three real seconds but declares `latency_ms=0` counts as instant, so declare what you measured.

## Retries: one `client_id`, one order

`UNKNOWN` means that no answer came. The order may or may not have arrived. Send the same order again with the same `client_id`: it can't trade twice, and you get the first answer, marked `duplicate`. The same id with different content is refused, also when the first order was lost on the way. After a refusal, use a new id.

## The process around an agent file

| Limit | Default |
|---|---|
| Real time per answer | 5 s (`--timeout`). Loading the file may take 20 s |
| Output per answer | 64 KB of text |
| Memory | 1 GB, checked after each answer, not enforced in between |
| Child processes | killed with the agent, unless they moved to a session of their own. Those keep running |
| Restarts after a crash, hang or memory overrun | 2, with a fresh process and `info.restarted = True`; then the agent is stopped |
| Network | refused; `--allow-loopback` opens this computer only |
| Environment variables that look like secrets | not passed on |

An answer must name the question it belongs to, so an agent that writes to the harness's connection by itself counts as crashed.

This is protection against accidents, **not a sandbox**. An `Agent` object given to `orderanvil.run()` in Python runs inside your process, without hard deadlines or the network guard.

## Recorded model answers

`--agent recorded:FILE.jsonl` plays one line per observation: `{"text": "<raw output>", "latency_ms": 900, "usage": {"input_tokens": 800, "output_tokens": 40, "source": "provider response"}}`. After the last line it holds.
