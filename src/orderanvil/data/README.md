# Your agent

**SIMULATION ONLY. No real funds, no live securities.**

```bash
orderanvil run --agent my_agent.py --out runs/first
orderanvil test --agent my_agent.py --out runs/smoke
orderanvil replay --agent my_agent.py --data fixture.csv --out runs/replay
orderanvil run --agent recorded:recorded.jsonl --out runs/recorded
```

- `my_agent.py` runs with your own permissions, in a separate process. That is not a sandbox: only run code you trust.
- `fixture.csv` is a small **synthetic fixture**, not market data. Copy its format, and `fixture.meta.json`, for data you are allowed to use.
- `recorded.jsonl` shows how to test the answers of a language model that you recorded earlier. No model is called.
