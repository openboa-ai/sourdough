# Reconcile non-fill economic sources and coverage

Document Class: **Normative Change Specification** · Responsible components: investment subledger for venue account movements; company accounting for operating actuals; quant performance for coverage and the common valuation cut. [Feature intent](../intent.md) · [Cost-inclusive statement](../close-period/spec.md)

## Boundary and requirements

Before close, pin company/account, reporting currency, period, inclusive boundaries, venue statement revision, expected source inventory, mark coverage and company usage/billing evidence. For the declared instrument and environment, classify signed funding, other venue cash movements, external flows, fees and corrections by stable source identity and currency. Do not infer settled funding from a forecast. The investment subledger ingests or flags non-fill account movements exactly once and reconciles its opening balance plus movements to the independent venue statement; the accounting service journals mapped events and model, data and infrastructure actuals exactly once. Performance joins their receipts at the same cut and records outstanding sources, responsible owner and next check.

**FR-1:** Deduplicate redelivery by source identity, reject changed amounts under the same identity, retain a linked correction and recompute affected statements. Separate external capital from profit; remove internal transfers at consolidation. Include expected billing periods even when no usage receipt has arrived.

**FR-2:** Issue complete coverage only when the declared source inventory, venue statement, valuation and cost receipts reconcile to the cut. Missing statement ranges, unresolved mapping, unknown costs or unavailable FX make the affected company-net result unavailable or incomplete, never zero. Preserve a complete trading-only series where its own sources are sufficient.

**NFR:** All comparisons use exact currency units and unrounded amounts; each source is posted once even across restart or delayed acknowledgments. Retain source revisions and superseded close receipts.

The first operating-cost join binds the company, window ID, currency, dated cut, operating chart and declared cost-source identities into the sealed inventory revision. Later actual amounts and evidence revisions are not part of that inventory hash. Read the exact company accounting close and require a matching, nonempty inventory, the window currency and precisely matching coverage, assessed after the window closes. A dated accounting close proves only complete UTC accounting days; sub-day windows need a finer-cut accounting source. Paper fill fees already reflected in venue cash do not belong to this operating-cost inventory. A missing or incompatible close supplies no verified amount, and a matching incomplete close retains accounting's responsible owners and recheck evidence. This join does not assert valuation, FX, or total-return coverage.

For costs joined to a valuation amount, the sealed inventory also binds the accounting scale. Convert covered amounts only to an exact integral count in the requested scale of the same currency. Unknown scale, nonintegral conversion, and different currencies are unavailable, not zero or an assumed exchange rate.

For the managed buy-only cash-spot sandbox, freeze a count and digest of the original venue fill prefix in the same read snapshot as the balance and quote. Between two ordered, eligible cuts for the same sealed window, read those original prefixes again from the bound venue, excluding later entries. Match source IDs and exact signed cash and lot movements, including each fee once. Reject altered prefixes, missing event times, fills outside the cut interval, or unexplained movements. The scope has no venue funding or capital-movement route after provisioning; this contract does not impute zero for other environments. Retain both cut revisions and original fill identities. A reconciled interval is not full-window coverage and does not establish company-net return without the other sources.

## Independent cases

| Case | Evidence and expected result |
| --- | --- |
| No trade, cost and funding | With independently supplied opening equity 1,000, no fills, venue funding −2 and company compute expense −3 paid outside the venue account, the investment book falls to 998 and the company-net close reports −5. Compare venue statement, source IDs, journal and independent worksheet. |
| Missing and late | Omit the expected compute receipt: company-net is incomplete, not −2 or zero cost. Deliver the receipt after close and redeliver funding after restart: publish a linked corrected revision with one funding posting and one expense. |
| Conflict and flow | Send a changed amount under an existing ID and an internal transfer: flag the conflict; do not book it twice or classify the transfer as an external contribution. An authorized correction retains both versions. |

This is a proposed contract and no product observation. Numerical policies and eligible source types must be pinned for the selected paper account before its prospective window.
