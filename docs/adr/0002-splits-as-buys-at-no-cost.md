---
status: accepted
date: 2026-12-06
decision-makers: Marcel Bruckner
---

# A stock split as a buy of the units added, at a price of 0

## Context and Problem Statement

A stock split (Netflix, 10-for-1, November 2025) or bonus shares add units to a position without any money moving. Trade Republic lists them in the activity log as a corporate action (`SSP_CORPORATE_ACTION_NO_CASH`, older `ssp_corporate_action_invoice_shares`, `SSP_CORPORATE_ACTION_ACTIVITY`, or no eventType at all as Netflix's split; subtitle `Aktiensplit` or `Bonusaktien`) whose detail holds the units added (`Aktien hinzugefügt`), not the new total. Up to 0.3.2 the plugin read none of them, so such a held position's trades did not add up to its units and the whole sync failed (issue #11). ADR 0001 assumed Trade Republic doesn't list splits; it does.

Securo's own ledger has a `split` kind, but its plugin contract (`Trade.kind`, up to Securo 0.25.0) takes only `buy` and `sell`, and a synced holding can't hold a split.

## Considered Options

- A buy of the units added, at a price of 0 and no fee, on the day of the event.
- Rewriting the trades before the split: units times the ratio, prices divided by it.

## Decision Outcome

Chosen option: **a buy at a price of 0**, because Securo keeps cost by weighted average: such a buy leaves the cost basis as it was, multiplies the units, divides the average price by the split's ratio, and later sales realize the same gain as after a split. It is also what Trade Republic itself lists, needs no ratio worked out from rounded units, and leaves the remembered trades as they were read.

Only events that add units of the same security are mapped this way. A reverse split, an exchange or a merger also removes units, and a spin-off adds units of another security: a sale at 0 would realize a loss that never happened, so those stay unmapped, and a held position they touch fails the sync with a message naming its other event types.

### Consequences

- Good, because a position with a split comes in with its whole history, and its invested amount stays what was paid.
- Bad, because before the split the ledger shows the units as they were then, not split-adjusted, and the split shows as a buy at 0 rather than as a split.
