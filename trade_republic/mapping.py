"""Trade Republic answers as Securo contract 1 records.

Anything this module does not recognise stops the sync with BankSyncError: an
unexpected answer must never become an empty list, which Securo would read as
"everything is gone" and archive.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import hmac
import re
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from zoneinfo import ZoneInfo

from trade_republic.client import BankSyncError

BERLIN = ZoneInfo("Europe/Berlin")
CENT = Decimal("0.01")
# Timeline statuses: what each becomes in Securo. None: not reported.
STATUSES = {"EXECUTED": "posted", "PENDING": "pending", "CANCELED": None, "CANCELLED": None}
HOLDING_TYPES = {"stock": "stock", "fund": "etf", "crypto": "crypto", "bond": "investment", "derivative": "investment"}
MAX_PAGES = 1000


def _digest(salt: str, prefix: str, *values) -> str:
    content = "\x1f".join(str(v) for v in values).encode()
    return prefix + hmac.new(bytes.fromhex(salt), content, hashlib.sha256).hexdigest()[:40]


def _decimal(value, what: str) -> Decimal:
    try:
        number = Decimal(str(value))
    except InvalidOperation, TypeError, ValueError:
        raise BankSyncError(f"Trade Republic sent an unreadable {what}; nothing was imported") from None
    if not number.is_finite():
        raise BankSyncError(f"Trade Republic sent an invalid {what}; nothing was imported")
    return number


def _money(value: Decimal) -> str:
    return str(value.quantize(CENT, rounding=ROUND_HALF_UP))


def _day(timestamp) -> dt.date:
    try:
        moment = dt.datetime.strptime(str(timestamp), "%Y-%m-%dT%H:%M:%S.%f%z")
    except ValueError:
        try:
            moment = dt.datetime.fromisoformat(str(timestamp))
        except ValueError:
            raise BankSyncError("Trade Republic sent an event without a readable date; nothing was imported") from None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=dt.UTC)
    return moment.astimezone(BERLIN).date()


def _text(value, size: int) -> str:
    return " ".join(str(value or "").split())[:size]


def account_row(cash: list, salt: str) -> dict:
    if not isinstance(cash, list) or len(cash) != 1 or not isinstance(cash[0], dict):
        raise BankSyncError("Trade Republic returned no single cash account; nothing was imported")
    entry = cash[0]
    number = str(entry.get("accountNumber") or "")
    currency = str(entry.get("currencyId") or "")
    if not number or len(currency) != 3:
        raise BankSyncError("Trade Republic returned an incomplete cash account; nothing was imported")
    return {
        "external_id": _digest(salt, "tr-acct-", number),
        "name": "Trade Republic",
        "type": "checking",
        "balance": _money(_decimal(entry.get("amount"), "balance")),
        "currency": currency.upper(),
        "masked_number": number[-4:],
        "institution_name": "Trade Republic",
    }


def transaction_rows(events: list[dict]) -> list[dict]:
    rows, seen = [], set()
    for e in events:
        if not isinstance(e, dict) or not e.get("id"):
            raise BankSyncError("Trade Republic sent a timeline event without an id; nothing was imported")
        if e["id"] in seen:
            continue
        seen.add(e["id"])
        status = e.get("status")
        if status not in STATUSES:
            raise BankSyncError(f"Trade Republic sent an unknown event status ({_text(status, 30)}); nothing was imported")
        if STATUSES[status] is None or e.get("deleted") or e.get("hidden"):
            continue
        amount = e.get("amount")
        if not isinstance(amount, dict) or amount.get("value") is None:
            raise BankSyncError("Trade Republic sent an event without an amount; nothing was imported")
        value = _decimal(amount["value"], "amount")
        title = _text(e.get("title"), 200) or "Trade Republic"
        rows.append(
            {
                "external_id": f"tr-{_text(e['id'], 120)}",
                "description": title,
                "payee": title,
                "amount": _money(abs(value)),
                "type": "debit" if value < 0 else "credit",
                "date": _day(e.get("timestamp")).isoformat(),
                "currency": str(amount.get("currency") or "EUR").upper(),
                "status": STATUSES[status],
                "provider_category": _text(e.get("eventType"), 100) or None,
                "raw_data": {"eventType": e.get("eventType"), "subtitle": _text(e.get("subtitle"), 200)},
            }
        )
    return rows


async def paged_events(read_page, since: dt.date | None) -> list[dict]:
    """All timeline events (newest first) down to `since`, following the `after` cursor."""
    events, cursor, used = [], None, set()
    for _ in range(MAX_PAGES):
        page = await read_page(cursor)
        items = page.get("items") if isinstance(page, dict) else None
        if not isinstance(items, list):
            raise BankSyncError("Trade Republic sent an unreadable timeline page; nothing was imported")
        for item in items:
            if since is not None and _day(item.get("timestamp")) < since:
                return events
            events.append(item)
        cursor = (page.get("cursors") or {}).get("after")
        if not cursor or cursor in used:
            return events
        used.add(cursor)
    raise BankSyncError("the Trade Republic timeline did not end; nothing was imported")


# Timeline events that move units: each becomes a buy or sell on its position.
TRADE_EVENTS = frozenset(
    {
        "ORDER_EXECUTED",
        "TRADING_SAVINGSPLAN_EXECUTED",
        "TRADING_TRADE_EXECUTED",
        "TRADE_INVOICE",
        "SAVINGS_PLAN_EXECUTED",
        "SAVINGS_PLAN_INVOICE_CREATED",
        "TRADE_CORRECTED",
        "BENEFITS_SAVEBACK_EXECUTION",
        "BENEFITS_SPARE_CHANGE_EXECUTION",
        "SAVEBACK_AGGREGATE",
        "SPARE_CHANGE_AGGREGATE",
    }
)
# Events that move units in a way not mapped yet: refusing them keeps the
# history from silently not adding up.
UNIT_EVENTS_REFUSED = frozenset(
    {
        "SSP_SECURITIES_TRANSFER_OUTGOING",
        "ACQUISITION_TRADE_PERK",
        "IPO_SUBSCRIPTION_ALLOCATION",
        "IPO_TRADE_EXECUTED",
        "SSP_CORPORATE_ACTION_INVOICE_SHARES",
    }
)
# Activity log entries that bring units in: a transfer from another bank
# (no price: see price_transfers) and free shares Trade Republic gave.
TRANSFER_IN = "SSP_SECURITIES_TRANSFER_INCOMING"
ACTIVITY_TRADE_EVENTS = frozenset({TRANSFER_IN, "STOCK_PERK_REFUNDED"})
# A corporate action paid in shares of the same security, one per layout pytr
# knows (its tests/events/aktiensplit*.json and bonusaktien*.json): a stock
# split or bonus shares. Only these subtitles: a spin-off adds units of
# another security, a reverse split or exchange removes units as well.
SHARES_ADDED_EVENTS = frozenset({"SSP_CORPORATE_ACTION_NO_CASH", "SSP_CORPORATE_ACTION_INVOICE_SHARES", "SSP_CORPORATE_ACTION_ACTIVITY"})
SHARES_ADDED_SUBTITLES = frozenset({"Aktiensplit", "Bonusaktien"})
SHARES_ADDED = "Aktien hinzugefügt"
SHARES_REMOVED = "Aktien entfernt"
# A security swapped for another one unit for unit (pytr's
# tests/events/tausch_*.json): a new ISIN after a rename or a change of the
# share class. Trade Republic lists it once under each ISIN, with the units
# removed and added and no ISIN in the detail.
SWAP_SUBTITLE = "Tausch"
ISIN_IN_ICON = re.compile(r"logos/([A-Z]{2}[A-Z0-9]{9}[0-9])/")
# Bought for you (Saveback, round-ups): a buy whatever the sign of its amount.
BUY_ONLY_EVENTS = (
    frozenset({"BENEFITS_SAVEBACK_EXECUTION", "SAVEBACK_AGGREGATE", "BENEFITS_SPARE_CHANGE_EXECUTION", "SPARE_CHANGE_AGGREGATE"}) | ACTIVITY_TRADE_EVENTS
)
MICRO = Decimal("0.000001")
FREE = {"kostenlos", "gratis", "free"}


def _detail_number(text, what: str) -> Decimal:
    """A number as the detail pages show it: "1.234,56 €", "0,001234"."""
    cleaned = str(text or "").replace("\xa0", " ").replace("€", "").strip()
    if cleaned.lower() in FREE:
        return Decimal(0)
    if "," in cleaned:  # German: "1.234,56"
        return _decimal(cleaned.replace(".", "").replace(",", "."), what)
    if re.fullmatch(r"[1-9][0-9]{0,2}(\.[0-9]{3})+", cleaned):  # "1.234": thousands
        return _decimal(cleaned.replace(".", ""), what)
    return _decimal(cleaned, what)  # "0.022": free shares write a decimal point


def _rows(detail: dict) -> dict[str, str]:
    """Every titled text row of the detail, the Transaktion info page included."""
    found: dict[str, str] = {}

    def walk(sections):
        for section in sections if isinstance(sections, list) else []:
            data = section.get("data") if isinstance(section, dict) else None
            for r in data if isinstance(data, list) else []:
                # A row's detail is usually an object; a document row's is plain text.
                detail_of_row = r.get("detail") if isinstance(r, dict) else None
                if not isinstance(detail_of_row, dict):
                    continue
                info = detail_of_row.get("action")
                if isinstance(info, dict) and isinstance(info.get("payload"), dict):
                    walk(info["payload"].get("sections"))
                text = detail_of_row.get("text")
                if isinstance(text, str):
                    found.setdefault(str(r.get("title") or ""), text)

    walk(detail.get("sections") if isinstance(detail, dict) else None)
    return found


_UNITS_TIMES_PRICE = re.compile(r"^\s*(?P<units>[0-9][0-9.,]*)\s*[x\u00d7]\s*(?P<price>\S.*)$")


def _units_and_price(transaktion: str | None, units: str | None, price: str | None) -> tuple[str | None, str | None]:
    """Units and price from a Transaktion row that holds both, "<units> x  <price>", as older round-ups and Saveback
    show it without an info page. Its units are written with a decimal point ("0.208318"), unlike the other rows."""
    match = _UNITS_TIMES_PRICE.match(transaktion or "")
    if not match:
        return units, price
    found_units = match["units"] if "," in match["units"] else match["units"].replace(".", ",")
    return units or found_units, price or match["price"]


def _row_names(rows: dict[str, str]) -> str:
    """The titles of a detail's rows, for an error a user can paste into an issue: never their values, and digits
    masked, since a title may be a date or a reference."""
    names = [re.sub(r"\d", "#", _text(title, 30)) for title in rows if title.strip()]
    return ", ".join(names[:15]) or "none"


def _isin(detail: dict, event: dict | None = None) -> str:
    """The security of a detail: its header's instrument link, else the event's logo (logos/<ISIN>/v2)."""
    found = _header_isin(detail)
    if not found and isinstance(event, dict):
        match = ISIN_IN_ICON.search(str(event.get("icon") or ""))
        found = match.group(1) if match else ""
    return found


def _header_isin(detail: dict) -> str:
    for section in detail.get("sections") or [] if isinstance(detail, dict) else []:
        action = section.get("action") if isinstance(section, dict) else None
        if section.get("type") == "header" and isinstance(action, dict) and action.get("type") == "instrumentDetail":
            return str(action.get("payload") or "")
    return ""


def event_type(event) -> str:
    """An event's type in capitals: older events write it in small letters (ssp_corporate_action_invoice_shares)."""
    return str(event.get("eventType") or "").upper() if isinstance(event, dict) else ""


def adds_shares(event) -> bool:
    """A stock split or bonus shares: units of the same security added, at no cost.

    Some splits come without an eventType (Netflix's of 2025, pytr's
    tests/events/aktiensplit_no_eventType.json): then the subtitle alone
    decides, as in pytr's subtitle_event_type_mapping.
    """
    return isinstance(event, dict) and event_type(event) in SHARES_ADDED_EVENTS | {""} and event.get("subtitle") in SHARES_ADDED_SUBTITLES


def is_swap(event) -> bool:
    """A security swapped for another (Tausch): see SWAP_SUBTITLE and apply_swaps."""
    return isinstance(event, dict) and event_type(event) in SHARES_ADDED_EVENTS | {""} and event.get("subtitle") == SWAP_SUBTITLE


def moves_units(event) -> bool:
    """Whether an event is one this plugin maps to a trade, and so reads in detail."""
    return (
        isinstance(event, dict)
        and (event_type(event) in TRADE_EVENTS | ACTIVITY_TRADE_EVENTS or adds_shares(event) or is_swap(event))
        and event.get("status") in ("EXECUTED", None)
        and not event.get("deleted")
        and not event.get("hidden")
    )


def _canceled(detail: dict) -> bool:
    """A detail whose header says it was cancelled: Trade Republic lists cancelled bonus shares beside the booked ones."""
    for section in detail.get("sections") or [] if isinstance(detail, dict) else []:
        if isinstance(section, dict) and section.get("type") == "header":
            data = section.get("data")
            return isinstance(data, dict) and str(data.get("status") or "").lower() in ("canceled", "cancelled")
    return False


def trade_id(salt: str, event_id) -> str:
    return _digest(salt, "tr-trade-", event_id)


def remembered(trades: dict[str, list[dict]]) -> dict[str, dict]:
    """`trades` keyed by their external id, each with its ISIN: kept in the connection's state."""
    return {t["external_id"]: {**t, "isin": isin} for isin, rows in trades.items() for t in rows}


def trade_rows(
    events: list[dict], details: dict[str, dict], salt: str, known: dict[str, dict] | None = None, swaps: list[dict] | None = None
) -> dict[str, list[dict]]:
    """The buys and sells in `events`, by ISIN; `details[id]` is each trade event's timelineDetailV2.

    A trade in `known` (see `remembered`) needs no detail: an executed trade
    does not change, and a correction arrives as an event of its own. A swap
    (Tausch) is no trade of its own: it goes into `swaps`, for apply_swaps.
    """
    trades: dict[str, list[dict]] = {}
    known = known or {}
    seen = set()
    for e in events:
        kind_of_event = event_type(e)
        if kind_of_event in UNIT_EVENTS_REFUSED and not adds_shares(e):
            raise BankSyncError(f"Trade Republic sent a {_text(kind_of_event, 60)} event, which this plugin cannot map yet; nothing was imported")
        if not moves_units(e) or e["id"] in seen:
            continue
        seen.add(e["id"])
        remembered_trade = known.get(trade_id(salt, e["id"]))
        if isinstance(remembered_trade, dict) and remembered_trade.get("isin"):
            trades.setdefault(remembered_trade["isin"], []).append({k: v for k, v in remembered_trade.items() if k != "isin"})
            continue
        detail = details.get(e["id"])
        if not isinstance(detail, dict):
            raise BankSyncError("Trade Republic sent no detail for a trade; nothing was imported")
        isin = _isin(detail, e)
        if not isin:
            raise BankSyncError("Trade Republic sent a trade without its security; nothing was imported")
        rows = _rows(detail)
        if is_swap(e):
            swap = None if _canceled(detail) else _swap(e, isin, rows)
            if swap is not None and swaps is not None:
                swaps.append(swap)
            continue
        if adds_shares(e):
            if _canceled(detail):
                continue
            _add_shares(trades, isin, e, rows, salt)
            continue
        units = rows.get("Aktien") or rows.get("Anteile") or rows.get("Shares")
        price = rows.get("Aktienkurs") or rows.get("Kurs") or rows.get("Anteilspreis") or rows.get("Price")
        if units is None or price is None:
            units, price = _units_and_price(rows.get("Transaktion"), units, price)
        if kind_of_event == TRANSFER_IN:
            price = ""  # priced by price_transfers from the position's average buy-in
        if units is None or price is None:
            raise BankSyncError(f"Trade Republic sent a {_text(kind_of_event, 60)} without units or price (rows: {_row_names(rows)}); nothing was imported")
        quantity = _detail_number(units, "number of units")
        buy_only = kind_of_event in BUY_ONLY_EVENTS
        raw_amount = (e.get("amount") or {}).get("value")
        # Activity log entries (transfers, free shares) carry no amount.
        amount = Decimal(0) if raw_amount is None and buy_only else _decimal(raw_amount, "amount")
        if quantity <= 0 or (amount == 0 and not buy_only):
            raise BankSyncError(f"Trade Republic sent a {_text(kind_of_event, 60)} without units or amount; nothing was imported")
        trades.setdefault(isin, []).append(
            {
                "external_id": trade_id(salt, e["id"]),
                "kind": "buy" if buy_only or amount < 0 else "sell",
                "date": _day(e.get("timestamp")).isoformat(),
                "quantity": quantity,
                "price": None
                if kind_of_event == TRANSFER_IN
                else format(_detail_number(price, "price").quantize(MICRO, rounding=ROUND_HALF_UP).normalize(), "f"),
                "fee": _money(abs(_detail_number(rows.get("Gebühr", "0"), "fee"))),
            }
        )
    for rows in trades.values():
        _round_units(rows)
    return trades


def _add_shares(trades: dict[str, list[dict]], isin: str, event: dict, rows: dict[str, str], salt: str) -> None:
    """A stock split or bonus shares as a buy of the units added at a price of 0.

    Securo's contract knows only buys and sells. Under its weighted average
    a buy at 0 is what a split is: the units grow, the cost basis stays, the
    average price falls by the split's ratio, and later sales realize the
    same gain. Trade Republic's row holds the units added, not the new total
    ("Aktien hinzugefügt": 9 times the units held, for a 10-for-1 split).
    """
    added = rows.get(SHARES_ADDED)
    if added is None or "Aktien entfernt" in rows:
        raise BankSyncError(f"Trade Republic sent a {_text(event_type(event), 60)} without units added (rows: {_row_names(rows)}); nothing was imported")
    quantity = _detail_number(added, "number of units")
    if quantity <= 0:
        raise BankSyncError(f"Trade Republic sent a {_text(event_type(event), 60)} without units added; nothing was imported")
    trades.setdefault(isin, []).append(
        {
            "external_id": trade_id(salt, event["id"]),
            "kind": "buy",
            "date": _day(event.get("timestamp")).isoformat(),
            "quantity": quantity,
            "price": "0",
            "fee": "0.00",
        }
    )


def _swap(event: dict, isin: str, rows: dict[str, str]) -> dict | None:
    """A swap's units, or None in a layout without them: left unmapped, as every swap was before 0.3.4, and a
    position it leaves short fails check_trades_add_up."""
    removed, added = rows.get(SHARES_REMOVED), rows.get(SHARES_ADDED)
    if removed is None or added is None:
        return None
    return {
        "id": event["id"],
        "isin": isin,
        "timestamp": str(event.get("timestamp") or ""),
        "date": _day(event.get("timestamp")),
        "removed": _detail_number(removed, "number of units"),
        "added": _detail_number(added, "number of units"),
    }


def _units(rows: list[dict], until: dict | None = None) -> Decimal:
    """Buys minus sells, those on or before `until`'s date only if given."""
    return sum(
        (Decimal(t["quantity"]) * (1 if t["kind"] == "buy" else -1) for t in rows if until is None or dt.date.fromisoformat(t["date"]) <= until["date"]),
        Decimal(0),
    )


def _close(a: Decimal, b: Decimal) -> bool:
    return abs(a - b) <= max(Decimal("0.0001"), max(abs(a), abs(b)) * Decimal("0.000001"))


def _average_price(rows: list[dict]) -> Decimal:
    """What a position's units cost each, fees included, as Securo replays a ledger (its
    asset_transaction_service._recompute): a buy adds its units times its price plus its fee, a sale takes its units
    at the average cost, in date order and, on one day, in the order reported."""
    units = cost = Decimal(0)
    for t in sorted(rows, key=lambda t: t["date"]):
        quantity = Decimal(t["quantity"])
        if t["kind"] == "buy":
            cost += quantity * Decimal(t["price"] or 0) + Decimal(t["fee"])
            units += quantity
        elif units > 0:
            sold = min(quantity, units)
            cost -= cost / units * sold
            units -= sold
    return cost / units if units > 0 else Decimal(0)


def apply_swaps(trades: dict[str, list[dict]], swaps: list[dict], held: dict[str, Decimal], salt: str) -> None:
    """Each swap (Tausch) of one security for another, unit for unit, as a sale of the old one and a buy of the new
    one, both at the old position's average price (ADR 0003): no gain is realized, the cost basis moves over, and
    both positions keep their history. `held[isin]` is the units of each position in the depot.

    Trade Republic lists a swap under each ISIN (pytr #394), or under one of them only. The old security is the one
    listed whose trades up to the swap come to the units removed, or else the one position no longer held whose
    trades come to exactly those units; the new one is the other listed, or else the one held position whose trades
    fall short by exactly the units added, or else the one sold-out position whose trades sell exactly those units.
    A swap that is not unit for unit (a reverse split, a merger), or that can't be paired, stays unmapped, as before
    swaps were read: a held position it leaves short then fails check_trades_add_up.
    """
    groups: dict[tuple, list[dict]] = {}
    for swap in swaps:
        # By day: the two events of one swap need not carry the same second.
        groups.setdefault((swap["date"], swap["removed"], swap["added"]), []).append(swap)
    for (_, removed, added), listed in sorted(groups.items(), key=lambda item: item[0][0]):
        if not _close(removed, added):
            continue
        isins = {s["isin"] for s in listed}
        swap = min(listed, key=lambda s: str(s["id"]))
        old = [i for i in sorted(isins) if _close(_units(trades.get(i, []), swap), removed)] or [
            i for i in sorted(trades) if i not in isins and i not in held and _close(_units(trades[i], swap), removed) and _close(_units(trades[i]), removed)
        ]
        new = [i for i in sorted(isins) if i not in old] or [
            i for i, units in sorted(held.items()) if i not in old and _close(units - _units(trades.get(i, [])), added)
        ]
        if not new:
            # Sold out since: its trades sell the units the swap brought.
            new = [i for i in sorted(trades) if i not in old and i not in held and i not in isins and _close(-_units(trades[i]), added)]
        if len(old) != 1 or len(new) != 1:
            # Unmapped, as before swaps were read: a held position this leaves
            # short fails its own check, naming the sold-out positions' events.
            continue
        sold = _units(trades[old[0]], swap)
        price = format(_average_price(trades[old[0]]).quantize(MICRO, rounding=ROUND_HALF_UP).normalize(), "f")
        day = swap["date"].isoformat()
        trades[old[0]].append(
            {
                "external_id": trade_id(salt, f"{swap['id']}:out"),
                "kind": "sell",
                "date": day,
                "quantity": format(sold.normalize(), "f"),
                "price": price,
                "fee": "0.00",
            }
        )
        trades.setdefault(new[0], []).append(
            {
                "external_id": trade_id(salt, f"{swap['id']}:in"),
                "kind": "buy",
                "date": day,
                "quantity": format(added.quantize(MICRO, rounding=ROUND_HALF_UP).normalize(), "f"),
                "price": price,
                "fee": "0.00",
            }
        )


def _round_units(rows: list[dict]) -> None:
    """Units to Securo's six decimals, so that the position after each trade is the exact one rounded.

    Rounding each trade alone lets the errors add up past Securo's tolerance
    over many small trades; rounding the running position keeps the sum
    within half a millionth of the exact one. Rows read from a remembered
    sync already carry a string and stay as they are.
    """
    exact = previous = Decimal(0)
    for t in sorted(rows, key=lambda t: (t["date"], t["kind"] != "buy", t["external_id"])):
        step = Decimal(t["quantity"]) if isinstance(t["quantity"], str) else t["quantity"]
        exact += step if t["kind"] == "buy" else -step
        position = exact.quantize(MICRO, rounding=ROUND_HALF_UP)
        quantity = abs(position - previous) or MICRO
        previous = position if abs(position - previous) else previous + (quantity if t["kind"] == "buy" else -quantity)
        t["quantity"] = format(quantity.normalize(), "f")


def price_transfers(trades: dict[str, list[dict]], positions: dict[str, tuple[Decimal, Decimal]]) -> None:
    """Price each transfer in from Trade Republic's average buy-in (`positions[isin]`: units held, average).

    A transfer carries no price; Trade Republic keeps the cost it was told in
    the position's average buy-in. What that average says the position cost,
    less what its buys cost, is what the transferred units cost. Without a
    held position, or with a sale in between (the average then no longer
    adds up this way), the average itself is used, and 0 without either.
    """
    for isin, rows in trades.items():
        transfers = [t for t in rows if t["price"] is None]
        if not transfers:
            continue
        units, average = positions.get(isin, (Decimal(0), Decimal(0)))
        price = average
        moved = sum((Decimal(t["quantity"]) for t in transfers), Decimal(0))
        if units > 0 and moved > 0 and not any(t["kind"] == "sell" for t in rows):
            bought = sum((Decimal(t["quantity"]) * Decimal(t["price"]) for t in rows if t["price"] is not None), Decimal(0))
            implied = (units * average - bought) / moved
            if implied > 0:
                price = implied
        for t in transfers:
            t["price"] = format(price.quantize(MICRO, rounding=ROUND_HALF_UP).normalize(), "f")


TRADE_KEYS = {"external_id", "kind", "date", "quantity", "price", "fee", "isin"}


def valid_known(known: dict) -> dict[str, dict]:
    """The remembered trades that are well formed; any other is dropped and read again."""
    valid = {}
    for key, t in (known or {}).items():
        try:
            ok = (
                isinstance(t, dict)
                and set(t) == TRADE_KEYS
                and t["external_id"] == key
                and t["kind"] in ("buy", "sell")
                and isinstance(t["isin"], str)
                and len(t["isin"]) == 12
                and Decimal(t["quantity"]) > 0
                and Decimal(t["price"]) >= 0
                and Decimal(t["fee"]) >= 0
                and dt.date.fromisoformat(t["date"]) is not None
            )
        except InvalidOperation, TypeError, ValueError, KeyError:
            ok = False
        if ok:
            valid[key] = t
    return valid


def closed_holding_rows(trades: dict[str, list[dict]], events: list[dict], salt: str, held: set[str]) -> list[dict]:
    """A position no longer in the depot, reported closed with its trades so Securo keeps its history."""
    names = {trade_id(salt, e.get("id")): _text(e.get("title"), 255) for e in events if isinstance(e, dict)}
    rows = []
    for isin, isin_trades in sorted(trades.items()):
        if isin in held:
            continue
        left = sum((Decimal(t["quantity"]) * (1 if t["kind"] == "buy" else -1) for t in isin_trades), Decimal(0))
        if abs(left) > Decimal("0.0001"):
            # Sold out but its trades don't come to zero (a split Trade
            # Republic doesn't list): no history rather than a wrong one.
            continue
        name = next((names[t["external_id"]] for t in isin_trades if names.get(t["external_id"])), isin)
        rows.append(
            {
                "external_id": f"tr-pos-{isin}",
                "name": name,
                "currency": "EUR",
                "quantity": "0",
                "current_value": "0.00",
                "is_withdrawn": True,
                "isin": isin,
                "trades": isin_trades,
            }
        )
    return rows


def _other_events(isin: str, events: list[dict]) -> str:
    """The types and subtitles of the events about `isin` that are not trades here, for an error a user can paste
    into an issue: no amounts, and digits masked."""
    seen = []
    for e in events or []:
        if not isinstance(e, dict) or moves_units(e) or f"logos/{isin}/" not in str(e.get("icon") or ""):
            continue
        name = re.sub(r"\d", "#", f"{_text(event_type(e), 60) or 'no type'} ({_text(e.get('subtitle'), 40) or 'no subtitle'})")
        if name not in seen:
            seen.append(name)
    return ", ".join(sorted(seen)[:12]) or "none"


def check_trades_add_up(holdings: list[dict], trades: dict[str, list[dict]], events: list[dict] | None = None) -> None:
    """Each position's buys minus sells must give its units, as Securo checks them.

    Securo drops a set that doesn't add up with only a log line; failing here
    names the position instead, and the other events about it in `events`
    (timeline and activity log), so an event this plugin does not map yet is seen.
    """
    held = {h["isin"] for h in holdings}
    for holding in holdings:
        rows = trades.get(holding["isin"], [])
        target = Decimal(holding["quantity"])
        position = sum((Decimal(t["quantity"]) * (1 if t["kind"] == "buy" else -1) for t in rows), Decimal(0))
        largest = max([abs(target), *(Decimal(t["quantity"]) for t in rows)])
        if abs(position - target) > max(Decimal("0.0001"), largest * Decimal("0.000001")):
            # A security whose units moved to this one (a new ISIN) is left with units it no longer holds.
            left = [i for i in sorted(trades) if i not in held and abs(_units(trades[i])) > Decimal("0.0001")]
            sold_out = "; ".join(f"{i} ({_other_events(i, events)})" for i in left[:5]) or "none"
            raise BankSyncError(
                f"the trades of {holding['isin']} do not add up to its units in Trade Republic "
                f"(an event type this plugin does not map yet? its other events: {_other_events(holding['isin'], events)}; "
                f"sold-out positions left with units: {sold_out}); nothing was imported"
            )


def holding_rows(portfolio: dict, prices: dict[str, Decimal], types: dict[str, str]) -> list[dict]:
    """One holding per position, valued at `prices[isin]`; `types[isin]` is the instrument's typeId."""
    categories = portfolio.get("categories") if isinstance(portfolio, dict) else None
    if not isinstance(categories, list):
        raise BankSyncError("Trade Republic sent an unreadable depot; holdings were not changed")
    rows = []
    for category in categories:
        positions = category.get("positions") if isinstance(category, dict) else None
        if not isinstance(positions, list):
            raise BankSyncError("Trade Republic sent an unreadable depot category; holdings were not changed")
        for p in positions:
            isin = str(p.get("isin") or "")
            if isin not in prices:
                raise BankSyncError("Trade Republic sent no price for a position; holdings were not changed")
            size = _decimal(p.get("netSize"), "position size")
            buy_in = _decimal(p.get("averageBuyIn") or 0, "buy-in price")
            rows.append(
                {
                    "external_id": f"tr-pos-{isin}",
                    "name": _text(p.get("name"), 255) or isin,
                    "type": HOLDING_TYPES.get(types.get(isin, ""), "investment"),
                    "currency": "EUR",
                    "quantity": format(size.normalize(), "f"),
                    "unit_price": str(prices[isin]),
                    "current_value": _money(size * prices[isin]),
                    "purchase_price": _money(size * buy_in),
                    "isin": isin,
                }
            )
    return rows
