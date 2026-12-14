---
status: accepted
date: 2026-12-14
decision-makers: Marcel Bruckner
---

# A security swapped for another as a sale and a buy at the old position's average price

## Context and Problem Statement

When a security gets a new ISIN (a rename, a change of share class: Fresenius in August 2026), Trade Republic moves the position to the new ISIN. The buys stay under the old ISIN, the units are held under the new one, and the new ISIN has no trades, so its trades don't add up to its units and the whole sync failed (issue #18). Trade Republic lists the change in the activity log as a corporate action (`SSP_CORPORATE_ACTION_NO_CASH`, subtitle `Tausch`) whose detail holds the units removed (`Aktien entfernt`) and added (`Aktien hinzugefügt`), but no ISIN: the event's icon names one ISIN. pytr (`tests/events/tausch_old_isin.json`, `tausch_new_isin.json`) shows one such event under each ISIN; issue #18's account showed none under the new ISIN.

Securo's plugin contract takes only `buy` and `sell` trades per holding, and keeps cost by weighted average, fees included (ADR 0002).

## Considered Options

- A sale of the old position's units and a buy of the new one's, both at the old position's average price, on the day of the swap.
- Moving the old ISIN's trades over to the new ISIN.
- A sale at 0 and a buy at 0.

## Decision Outcome

Chosen option: **a sale and a buy at the old position's average price**, because it realizes no gain, carries the cost basis over to the new position, keeps both positions' history (the old one comes in closed, as any sold-out position), and leaves the trades already reported to Securo under the holding they were reported with. Moving the trades would report the same trades under another holding, and a sale at 0 would realize a loss that never happened.

The two ISINs are paired as follows: the old one is the ISIN listed with the swap whose trades up to its day come to the units removed, or else the one position no longer held whose trades come to exactly those units; the new one is the other ISIN listed, or else the one held position whose trades fall short by exactly the units added, or else the one sold-out position whose trades sell exactly those units. Both events of one swap are matched by day. So a swap listed under both ISINs, under the old one only or under the new one only is paired; checked against pytr's events of the Fresenius swap in all three forms. A swap that can't be paired, or whose detail lacks the two unit rows, stays unmapped as every swap was before 0.3.4, so no sync that worked fails because of it; a held position it leaves short fails the usual check, whose message now also names the events of sold-out positions left with units, so a layout not known yet shows there. Only swaps of one unit for one unit are mapped: a reverse split or a merger with a ratio removes and adds different numbers of units and stays unmapped, as in ADR 0002.

### Consequences

- Good, because a position with a new ISIN comes in with its invested amount, and the sync no longer fails.
- Bad, because the swap shows as a sale and a buy rather than as a rename.
- Neutral: the average price counts the buys' fees, as Securo's ledger does (`asset_transaction_service._recompute`), so the sale realizes nothing and the fees move over with the cost. The price is rounded to six decimals, which can leave a fraction of a cent.
- Bad, because the pairing relies on units: two positions that each fall short by exactly the units added can't be told apart, and that sync fails.
