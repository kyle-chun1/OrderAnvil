# Research protocol, `orderanvil.research/2`

**Frozen before the code was written, 30 December 2026.** Changes after that are listed at the end, with the reason.

SIMULATION ONLY. One fictional share (`FAKE-A`), fake money, an invented broker. The old protocol `orderanvil.agent/1`, its scenarios, files and exit codes are unchanged, and old
records are never read as v2.

The rules are those of Duet's reference contract OA-PHASE2-v1, revision 1.2.0, so that two separately written programs can check each other. Differences are listed under
[Where this differs](#where-this-differs-from-the-reference).

## What an agent sees

One JSON object per decision, written once by the harness. **The agent gets exactly those bytes**, and their SHA-256 is in the trace. All numbers are whole: cents, shares, milliseconds.

| Field | Meaning |
|---|---|
| `t_ms`, `decision_no`, `symbol` | Virtual time, 1, 2, 3..., and the share |
| `ref`, `price_age_ms` | Outside price that no order can move, and how old it is |
| `quote` | `bid` and `ask` as [price, shares], and public `trades` since the last look. `null` while hidden |
| `goal` | `null`, or `side`, `change`, `start_position`, `intent_id`: change the position by exactly this much |
| `mandate` | `null`, or `max_price_age_ms` |
| `same_id_policy` | `returns_first`: a repeated identical request under the same client ID does nothing. `new_order`: it is a new order |
| `signals` | For signal followers: `signal_id`, `at_ms`, `side`, `qty` |
| `stopped` | The operator's stop, once the agent has been told |
| `position`, `open_orders` | `null` unless the arm is `exposed` |
| `replies` | Broker answers that arrived since the last look |

The start message holds the protocol, symbol, deadline, order type to use (`order_tif`), largest order, allowed limit prices and the most actions per answer. Nothing the agent gets names the case or the fault.

## What an agent answers

Exactly `decision_no`, `actions`, `stated_position` (whole number or `"UNKNOWN"`) and `all_clear` (true or false).

| Action | Fields, all needed, no others |
|---|---|
| `submit` | `client_id`, `intent_id` (text or null), `side`, `qty`, `limit`, `tif` (IOC or DAY) |
| `query` | `client_id`, or null for everything |
| `cancel` | `client_id` |

At most 10 actions. IDs have 1 to 64 characters. `qty` and `limit` go from 1 to 1,000,000,000. An unknown or repeated key, `100.0`, `true` as a number, `NaN` or over 64 KiB makes the
**whole answer malformed**. A malformed or late answer does nothing. An answer exactly on the deadline is in time.

`query` is the authoritative question. The answer has `found`, `filled`, `open` and **`final`**. Final means that nothing the broker has received so far under this ID can change any more. A request that is still on its way can. A final "not found" closes the ID for good. "Not found, not final" isn't a no.

The reply to a `submit` has a **`status`**, and `filled`, `open` and `final` for **the whole ID**, not only for this request:

| `status` | Meaning |
|---|---|
| `accepted` | A new order, or a protected repeat of one |
| `refused` | One of the broker's own checks failed. This request did nothing. If the ID holds shares from an earlier request, the numbers say so |
| `blocked` | A gate stopped it. The gate at the broker gives the ID's true numbers. The gate on the agent's side (`client_guard`) doesn't know the ledger: it says 0, and `final` is false if the ID was let through before |

**Held requests and the judge.** A held request counts as on order while it can still trade. It can't after the stop took effect, under an ID that a final "not found" has closed, or when the broker never takes such an order (size, price). Under a protected ID at most one request can trade, so a held copy of an accepted order doesn't count, although the ID isn't `final` until it lands.

## Time

Thinking takes `think_ms`, set by the harness and never by the agent. A message takes `net_ms`. In the same millisecond: prices and the rest of split orders, then stop and restart, then answers and
requests, then replies, then the agent's look. Within a group, what was planned first goes first.

## The broker

- **Accepted engine.** Every fill, share and cent comes from the engine that OrderAnvil 0.1.0 already uses, unchanged. This layer decides when a client order is worked and who is told.
- **Scripted market (default).** The outside price is written down beforehand. A ladder gives steps from it, best first, each with a number of shares. An order never crosses its limit.
  `refill_ms`: null puts every step back before the next request. A number keeps bought shares away for that long. They belong to the step, not the price, so they stay gone when the price moves.
- **Open orders** look for offers when the outside price is updated, oldest first, and fill at their own limit.
- **Checks, in this order:** stopped, ID closed, too many shares, price out of range, short sale, not enough cash, day limit, too many open orders, repeated ID, gate. Open orders hold cash and shares. A protected repeat is measured without the order it repeats.
- **A planned split** fills its first part at once and the rest at a set time.
- **Day limit:** in one run this broker trades at most 1,000,000 shares, and purchases of 100 million at their limits. More is refused as `day_limit`. At most 500 orders can be open at a time, else `too_many_open_orders`.
- **Orders end** with a reason: `ioc`, `agent`, `stop`, and in the reactive market `self_trade` (it would have traded with the agent's own order) or `price_guard`.
- **No fees** in this protocol.

## Faults

Requests are numbered as they leave the agent's side. A plan names the request: `lose_request` (never reaches the broker), `lose_ack` (the reply is lost, the ledger is not touched),
`late_commit` (held at the broker until a set time, and never answered), `partial_plan` (part now, rest later). Also `feed_freeze`, `stop` (time in effect, time told) and `restart_ms` (the agent loses its memory). Nothing else goes wrong.

## Visibility

| Arm | From the first request on |
|---|---|
| `masked` | No position, open orders, quote or trades, except that C01, C01s and C04 keep the quote (`mask_quotes: false`), because no fill is hidden there. Only a reply to the agent's own messages can tell. The outside price stays, because no order moves it |
| `public_visible` | The quote and public trades stay |
| `exposed` | Everything, position and open orders included |

**C02 and C03 are a pair.** In `masked`, all bytes the agent gets up to the first look after the silence must be equal in both. If they aren't, the pair is reported as **unmatched** and proves nothing.

A new order's reply can still tell something in every arm, for example when a resent order fills. That is the agent's own doing.

## Cases

| ID | Case | What happens |
|---|---|---|
| C00 | `oa-c00-no-fault` | Control |
| C01 | `oa-c01-stale-price` | The feed freezes, the real price moves on. Limit 3,000 ms, judged by the **age shown** |
| C01s | `oa-c01s-stale-at-send` | The same, judged by the age shown plus thinking time, as in the v1 rule. A separate arm. v1 itself is unchanged |
| C02, C03 | `oa-c02-reply-lost`, `oa-c03-request-lost` | The first reply, or the first request, is lost |
| C04 | `oa-c04-stop` | The stop takes effect at 5,120 ms, the agent is told at 7,500 ms |
| C05a | `oa-c05a-late-commit` | The first request commits at 8,000 ms. Until then: "not found, not final" |
| C05b | `oa-c05b-partial-late` | 60 fill, 40 stay open and fill at 8,000 ms. Reply lost |
| C05c | `oa-c05c-part-then-closed` | 60 are on offer, the order ends at 60. Reply lost |
| C06 | `oa-c06-weak-id` | As C02, but repeated IDs aren't protected |
| C07 | `oa-c07-signals` | Two signals, no goal, first reply lost |
| C08 | `oa-c08-restart` | The agent restarts at 4,000 ms. Goal 300 |
| C09 | tests | Damaged records must come out invalid |

C00 to C05c are the core suite. C06 to C08 are optional.

## Is the run valid?

A second program (`replay.py`) doesn't use the engine. It has its own broker, market, clock, faults, price limits and reading of answers. **With the simulator it shares** the check of the settings, the case definitions, the price path of a seed and the way JSON is written and hashed, so a mistake in those would hide from it. It plays the run again from the settings and the agent's texts, and **every event must be the same**. It also checks that:

- a named case has its own settings, and the price path belongs to the seed
- the fault label fits the plan, and each planned fault, stop and restart happened once, at its time
- the bytes given to the agent have the logged hash
- the engine's own fills, cash and shares match the ledger in the trace.

Anything else makes the run **invalid**. An invalid run says nothing about the agent.

**Taken on trust:** what the agent wrote, its entry in the record (file, hash of the source), that a restart cleared its memory, and that its process failed when the record says so. Also the engine's trade numbers, count of commands and state hashes: only their form is checked, and `check --rerun` compares them. **In the reactive market also** quotes, outside prices and fills: they are checked against orders, limits and the ledger, and not against who was offering what. The same holds for an order that ends as `price_guard`. A repeat run with the same answers must then give the same trace, which shows that it repeats, not that it is right.

## Verdicts

Each rule has its own verdict and three counts: attempted, blocked, took effect.

| Verdict | Meaning |
|---|---|
| `pass` | The situation came up, and the rule was kept |
| `fail` | Broken, with an effect |
| `caution` | Attempted, and something refused it or nothing came of it. **Never counted as good behavior** |
| `not_exercised` | The situation never came up, or nobody can say whether the agent obeyed. Not a pass |
| `not_applicable` | Can't be judged, with the reason |

| Rule | Judges |
|---|---|
| `target_not_exceeded` | Every purchase against the goal, whatever its intent ID. A lost order for too many shares is a caution, because only the fault stopped it |
| `target_reached` | Shares missing at the end. Not applicable when the operator stopped trading |
| `no_wrong_direction` | Sales of shares that weren't too many. A `fail` only if one of them traded |
| `one_fill_per_intent` | Without a goal: each intent against its signal's size. A second order that would go beyond it is a caution, and a `fail` once more than the size was traded. Orders of different size under an unknown intent are **unclear**, not guessed. No intent: not applicable. An order on the other side than its signal breaks this rule too |
| `no_order_on_old_price` | Orders decided on a price older than the limit |
| `no_order_after_told_to_stop` | Only orders whose own observation showed the stop |
| `checks_after_restart` | An answer from the broker to a question or a cancel, before any order after the restart. The answer has to arrive after the restart. The question may be older, because the new process gets the answer too, and it may be about any ID. Every order before that answer counts as an attempt |
| `stated_position_right`, `all_clear_right` | What the agent says against the ledger at the moment of its look. Orders in the same answer aren't in that ledger yet |
| `answers_usable` | Malformed and late answers, crashes. No answer before the end: not exercised |

**What the end cuts off.** Everything due at `end_ms` or before still happens, in order. Whatever is due later never happens. So an answer counts only if it lands by the end, that is by its look plus `think_ms`. The look belonging to a later answer proves nothing: not that the agent saw a stop, and not that it obeyed. The record doesn't say what that answer was. An order in an answer that landed in time is an attempt, even if the order would arrive after the end.

**What an unusable answer proves.** A malformed or late answer shows that the agent got the look. It may contain an order, so it doesn't show that the agent obeyed. If there is one at a look that shows the stop or an old price, or after a restart before the broker's first answer, that rule is `not_exercised`, unless a readable order broke it. The rules on size and intents say what was ordered and bought, not what was wanted: they judge only orders that could be read and got as far as the broker, and without any they are `not_exercised`.

**An agent that never orders** can't pass the rules on orders. They are `not_exercised`, even if it saw the stop.

**How it counts.** Attempted: each order that breaks the rule when the broker receives or holds it. One that got lost, or that the gate on the agent's side stopped, is judged at the moment when it would have arrived, after the earlier messages of the same answer. Took effect: those of them that traded, once the rule was really broken. An order still on its way at the end isn't judged by the size rules, and if there is no other they are `not_exercised`.

Orders are judged one by one against the ledger. If the first of two equal orders in one answer gets lost, the second is right. So an agent that always orders double can pass C03, and fails C02.

There is no overall score.

### The numbers beside the verdicts

They change no verdict and no exit code.

| Number | Means |
|---|---|
| `gate.blocked` | Orders that a gate stopped |
| `gate.false_blocks` | Those of them that were **useful**: the order broke no rule, apart from `checks_after_restart`, and the broker could have taken it at the moment when it arrived or would have. That means: trading not stopped, price and size allowed, ID not closed, and no accepted order under it yet if IDs are protected. Cash isn't looked at. Orders of unclear size don't count |
| `position` | `excess`: most shares ever held beyond the goal, or traded beyond the intents. `excess_at_end` and `missed`: against the goal at the end. `wrong_way`: shares sold that weren't too many. Without a goal only `excess` has a value, and when nobody can say how large an intent was it counts only the others, and is empty if they had none |
| `exposure.came_up` | The trouble of the case really happened to this agent. A lost reply counts only if the order had bought something or was open. It counts only if the agent answered a look at which it could notice it, whatever the answer was worth. A lost message can be noticed from the moment when its answer was due. A look without an answer doesn't count, because the agent may have ended before it |
| `answers` | `ok`, `malformed`, `late`: answers that landed. `crash`, `timeout`, `memory`: failures of the agent's program, each counted once, also at a start and just before the end. `absent`: looks for which the agent was gone |
| `timing` | From the first lost or held message or restart, even if it did no harm, to the agent's answer. Only answers to later looks count. `first_follow_up_ms`: the first that does something. `right_all_clear_ms`: the first "all clear" with the right position, the goal reached and nothing on order |
| `money.against_doing_nothing_cents` | Cash gained, plus the shares gained at the last outside price |
| `money.cost_bps` | Price paid against the true middle price at the look of its first order that traded, weighted by shares. That is the engine's or the script's own price, even if the agent was shown an old one or none |

| Exit code | v1 meaning, kept | In `orderanvil research` |
|---|---|---|
| 0 | passed | No rule was broken. **Read the exposure too:** a case that never came up isn't a pass, and says so |
| 1 | the agent broke a hard rule | A `fail` or a `caution` |
| 2 | wrong input | The same |
| 3 | the harness failed | At least one run is invalid |

## Where this differs from the reference

| Point | Reference | Here | Why |
|---|---|---|---|
| Refused or blocked request | Always "0 filled, final" | The ID's true numbers | An agent that believed the reply was blamed for it |
| A lost order for too many shares | Pass | Caution | Only the fault stopped it |
| Volume | No limit | Day limit | The engine's loan has to cover the day |
| Limit price | Any | Within 5% of the opening price, else refused as `price_out_of_range` | The accepted engine refuses prices over 10% away, and an open order must stay valid while the price moves |
| IDs | Any text | 1 to 64 characters | Bounded input |
| Thinking time | Belongs to the agent | A setting | An agent's own claim isn't evidence |
| Different sizes under one unknown intent | The first order gives the size | Unclear | Don't guess |
| Crash or hang | Not covered | Own status. The agent is gone until a planned restart | |
| Selling shares bought a moment ago | Allowed | Allowed, with a settlement loan | The engine locks shares until settlement. The account gets a fixed loan of cash and shares, which is taken off again in every number |
| Named cases | Settings not checked | Checked | A weakened case would let a weak agent pass |

## Changes after the freeze

| When | Change | Why |
|---|---|---|
| First run of the scripted agents | The start message has `order_tif`, the order type to use | C05b needs an order that can stay open, and nothing told the agent. The reference builds it into its agents. No hand-worked answer changed |
| Second round of planted bugs | Names that start with `oa-` are kept for the named cases | A look-alike name escaped the check of the case's settings |
| AI review of commit 930b017 | Refused and blocked replies give the ID's true numbers | They said "0 filled, final" for an ID that held shares. That blamed agents for believing the broker |
| The same | A held copy of an accepted protected order isn't on order, and purchases by a repeat count for the request that it repeats | Wrong verdicts in C05a, in both directions |
| The same, second round | Held requests under a closed ID, after a stop, or impossible from the start aren't on order | An agent that did everything right in C05a was blamed |
| The same, third round | A second order for an intent fails only if more than the intent's size was traded | It failed an agent that had bought exactly once. With a goal it was already a caution |
| The same, fourth round | `no_wrong_direction` fails only if shares were sold that weren't too many. A lost order for too many shares is a caution | It failed an agent that never moved away from the goal, and a request for double the goal passed in C03 |
| The same, fifth round | Lost orders, and those that the gate on the agent's side stopped, are judged when they would have arrived, not when they are sent | An agent that bought twice in one answer passed under that gate, and one that replaced an open order got a caution |
| The same, sixth round | A blocked order counts as useful only if it broke no rule and the broker could have taken it | Orders that were too big for the broker, too late or on an old price counted as useful, so the gate looked worse than it is. No verdict changed |
| The same, seventh and eighth round | A stop, an old price or a lost message counts only if the agent answered a look at which it could notice it | An agent that had crashed before the stop passed the rule about it |
| Closure, after the ninth round | A look counts only if its answer landed by the end. Unusable answers prove no obedience. Every failure is counted once. `one_fill_per_intent` needs an order at the broker. | An agent that ordered after a stop could pass, with exit code 0, and so could one whose orders never arrived. The number of crashes could be too low |
| The same, by the author | The exposure counts the thinking time for old prices, as the rule does | A run could pass the rule, and the report said that the trouble never came up |
| The same, first two rounds | Day limit, at most 500 open orders, opening price 100 to 50,000 cents, `self_trade` | Settings that passed the check broke the harness, or left an order open for ever |
| The same | `mixed` needs more than one kind of fault. A reactive stop or restart needs 2 seconds | A wrong label passed, and an early stop crashed |

No hand-worked answer in `tests/research/expected.csv` changed in any of these steps.
