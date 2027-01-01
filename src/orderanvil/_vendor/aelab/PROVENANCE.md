# Vendored engine core

These six Python files are byte-for-byte copies from the privately retained original delivery, the verified
Agentic Exchange Lab delivery (commit `94705223dae7ff18f427af860b60878b6b6e42ae` as reported by its author; no Git
history was shipped). They hold matching, risk checks, the ledger, settlement and surveillance indicators.

Do not edit them. `orderanvil doctor` and `tests/test_vendor.py` compare them with the hashes in
`orderanvil/venue.py`, and the tests also compare them with six original manifest entries in `docs/vendor-core.sha256`.
The lab is Kyle Chun's project; no public license has been chosen.
