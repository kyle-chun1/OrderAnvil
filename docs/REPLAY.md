# Replay of recorded quotes, format `orderanvil.replay/1`

Replay and the synthetic market are separate modes. In the synthetic market the agent trades with simulated traders, and the book reacts. In replay it trades against prices that are already fixed.

**Bring your own data, and only data you are allowed to use.** OrderAnvil ships none and downloads none. The bundled `fixture.csv` is a **synthetic fixture** with invented prices.

## Files

`quotes.csv` or `quotes.jsonl`, and next to it `quotes.meta.json`.

```csv
ts_utc,symbol,event,bid,bid_qty,ask,ask_qty,price,qty
2030-01-07T14:30:00.000Z,FIXT,QUOTE,99.90,100,100.10,50,,
2030-01-07T14:30:01.500Z,FIXT,TRADE,,,,,99.60,500
2030-01-07T14:30:04.000Z,FIXT,QUOTE,99.60,40,,,,
```

The metadata needs `format`, `kind` (`synthetic-fixture` or `user-supplied-recorded`), `source`, `license`, `provenance`, `timezone` (UTC), `tick_size`, `lot_size`, `price_adjustment` and `symbols`. Reports repeat it. In JSON Lines, prices are strings, so that no float can change them.

| Rule | Behavior |
|---|---|
| Time | UTC with `Z`, up to nanoseconds, in order to the nanosecond. Rounded **up** to a millisecond, so nothing is seen early. Records with equal times apply in file order, before any agent acts |
| Prices | Exact multiples of the tick, 0.01 to 1 per tick, up to 1,000,000 ticks |
| Symbols | Up to 5, letters and digits. They appear as `LAB-...` to show that the shares are fictional |
| Empty side | Allowed: nobody was quoting |
| Crossed or locked quotes, exact repeats | Refused, or with `"on_anomaly": "skip"` treated as no quote, or dropped, and counted in the report |
| Everything else that is wrong | Always refused, with the line number |
| Price bars (open, high, low, close) | Refused: they don't say what could have traded |
| Size of a file | Up to 200 MB and 1,000,000 records |
| Splits, dividends, holidays | Not handled. State in `price_adjustment` what was done to the prices |

## How orders fill

1. An order trades against the latest recorded bid or ask when it **arrives**, up to the recorded size. Later prices are never used.
2. A resting order fills only when a later quote crosses its price, and at its own price, even if the market jumped past it. Rule 10 has the one exception.
3. Recorded trades never fill anything, because the order's place in the real queue is unknown.
4. Without a quote on the other side there is no fill.
5. Only a two-sided quote makes prices fresh; trades and half quotes don't. After 5 seconds without one, orders count as trading on old prices. After 60 seconds they are refused.
6. Each UTC day is one session. It ends at midnight, and the next one opens with the next record. Trades settle on the next day in the file.
7. Trading starts once every symbol has had a two-sided quote, and orders still on their way when the data ends aren't executed.
8. The engine's volatility halt is off, because the recording has its own history. The 10% price collar stays on: a recorded side more than 10% from the mid can't be traded, which affects very cheap or illiquid shares.
9. At most 100,000 shares per side are shown, and fewer at extreme prices. The report counts this and the previous case under the data notes.
10. If a price moves to less than about half of a resting order's price, as after an unadjusted split, the engine cancels that order. The agent gets a notice.

## What replay can't tell you

- **Your own effect.** Recorded prices don't react, and size that you take is back with the next quote. Large or frequent orders look better than they would be.
- **Depth.** Only the best bid and ask are known. This is not a full order book.
- **Queues.** Resting orders may do better or worse in reality.
- **Anything validated.** The format was tested with small synthetic files only, never with real market data.
