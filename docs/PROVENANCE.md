# Where things come from

| Part | Source | License |
|---|---|---|
| `src/orderanvil/` except `_vendor` | Written for this project by an AI coding agent (Claude Code), at Kyle Chun's request | None chosen. Kyle Chun decides |
| `src/orderanvil/_vendor/aelab/`, 6 files | Unchanged copies from the Agentic Exchange Lab. Hashes are checked at the start of every run | Kyle Chun's project, none chosen |
| Original Agentic Exchange Lab delivery | Privately retained; only the six necessary engine files and the original hashes are included here. See [vendor-core.sha256](vendor-core.sha256) and [reference dependency notices](vendor-reference-third-party.md). | Kyle Chun's project; none chosen |
| `src/orderanvil/data/fixture.csv` | **Synthetic fixture** with invented prices and the invented symbol FIXT | As the project |
| `src/orderanvil/data/recorded.jsonl`, and the text of `mock-llm` | Written by hand. No model was called | As the project |
| Prices, traders and messages in the synthetic scenarios | Computed from the seed | As the project |

No market data was downloaded, bought or copied. No code from other trading or testing projects was used.

## Packages

**To use OrderAnvil: none**, only Python 3.11 or newer. Building the package needs `setuptools` (MIT).

For development, pinned with hashes in `requirements-dev.lock`: pytest, pytest-xdist, execnet, pluggy, iniconfig, mypy, mypy-extensions, librt, ast-serialize and ruff (MIT); pygments (BSD-2-Clause); packaging (Apache-2.0 or BSD-2-Clause); hypothesis and pathspec (MPL-2.0); sortedcontainers (Apache-2.0); typing-extensions (PSF-2.0). They aren't copied into this repository or its package. The licenses are those in the package metadata, not a legal review.
