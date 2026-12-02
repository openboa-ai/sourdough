# Recover the company when its working store is lost

Document Class: **Normative Feature Intent** · [Operations, oversight and recovery](../README.md) · [Documentation Index](../../../../README.md) · [Development lifecycle](../../../../engineering/lifecycle.md)

Primary Capability: [Detect interruption and continue](../../../../capabilities.md#continuity).

## Operating need

A supervisor can restart a dead process; it cannot reconstruct a missing or damaged `StateStore`.

## Observable outcome

A verified local checkpoint and retained events recover the same company, obligations and custody. If evidence is incomplete the company refuses new dependent risk.

## Scope of discretion

Restore within the existing identity and authorized environment. A fresh company, reset balances or concurrent writer is not recovery.

## Development changes

- [Recover a company from a verified checkpoint](restore/spec.md)
