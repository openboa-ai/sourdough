# Use one trading system with isolated environment bindings

Document Class: **Normative Feature Intent** · [Trading, risk and venues](../README.md) · [Documentation Index](../../../../../README.md) · [Development lifecycle](../../../../../engineering/lifecycle.md)

Primary Capability: [Authorize and resolve an effect](../../../../../capabilities.md#effects).

## Operating need

The company MUST research, decide, admit, dispatch, reconcile, book, and report through one unified `trading` `DomainPlugin` contract regardless of whether the execution tier is `agent_sandbox`, `company_paper`, or Board-promoted `company_live`. A pluggable, company-supervised trading execution runtime handles market data, backtests, simulated execution, and external exchange protocol translation behind secret-less `Connector`s. Sourdough owns authority, risk admission, Boundary A/B/C idempotency, ledger settlement, and crash reconciliation without coupling Core Company OS to any single third-party trading engine. An Agent or deterministic strategy program traverses identical admission controls across all tiers.

## Observable outcome

The company pins a specific environment binding per account and action. The same versioned trading core receives either a simulated or separately authorized external venue binding. It never silently upgrades a paper grant into real-money authority; paper, external test and live accounts, secrets, books, reservations and evidence remain isolated.

Market-data provenance and execution destination are independent bindings. A forward paper account can consume read-only current production market observations while every order goes only to its isolated simulated venue. A historical backtest consumes an archived, time-bounded source. An external non-production venue is a separate functional adapter test, not a substitute for either.

The company owns the operational lifecycle and configuration of the selected runtime, including approved dependency provisioning and status. Setup through a client is optional: a permitted Agent or Control Plane component can configure and start it within the mandate without a person manually launching a separate application. This is a planned integration, not evidence the runtime is installed or working.

## Scope of discretion

The board preauthorizes destinations and risk envelopes. A permitted company actor may select among already authorized bindings; an Agent cannot manufacture live authority. Changing a binding never moves an outstanding order, position or credential to another account. Unresolved prior effects remain owned and reconcilable. Unsupported capabilities block the affected action rather than faking venue equivalence.

## Development changes

- [Bind an execution environment to the shared trading core](bind/spec.md)
- [Launch and configure the selected trading runtime](launch/spec.md)
- [Qualify the trading-runtime integration against company contracts](qualify-engine/spec.md)

The [paper account contract](../paper-account/intent.md) remains the first isolated binding. The [parity acceptance](../../../../../acceptance/execution-parity/spec.md) measures common-core behavior separately from actual external venue qualification.
