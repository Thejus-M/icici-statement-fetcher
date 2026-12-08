"""Saves the ICICI card's figures into the shared transactions database.

The card page gives a summary, not a statement: what is due, what is
spent, and the limits. That maps onto the same `card_cycles` row every
HDFC card uses, so the widget shows an ICICI card beside them with no
special case — the account id carries the bank.

The card's transactions go through store.ingest.upsert_rows like every
other bank's: upserts only, nothing is ever deleted, and an empty read
writes nothing.
"""
from __future__ import annotations

import hashlib
import re
from collections import Counter
from pathlib import Path

from . import config, store


def _network(card_name: str | None) -> str | None:
    name = (card_name or "").lower()
    return "VISA" if "visa" in name else "RUPAY" if "rupay" in name else None


def to_rows(txns: list[dict], last4: str) -> list[dict]:
    """probe.read_transactions() rows -> the database's row shape (see
    HDFC's _rows). Amounts are rupees, negative for money out. An id is the
    hash of card, date, merchant, signed amount and which of the identical
    rows of that day it is, so it is the same on every run."""
    seen: Counter = Counter()
    rows = []
    for k, t in enumerate(txns):
        amount = -t["amount"] if t["direction"] == "debit" else t["amount"]
        key = (t["date"], t["merchant"], f"{amount:.2f}")
        occurrence = seen[key]
        seen[key] += 1
        digest = hashlib.sha256("|".join(["ICICI", last4, *key, str(occurrence)]).encode("utf-8")).hexdigest()[:16]
        rows.append({
            "id": f"icici-{digest}",
            "date": t["date"],
            "merchant": t["merchant"],
            "amount": amount,
            "currency": "INR",
            "status": "unsettled" if t.get("status") in ("Unbilled", "Pending") else "settled",
            "rawStatementRowId": f"icici-{digest}",
            "seq": len(txns) - k,
        })
    return rows


def save_transactions(account_id: str, txns: list[dict], last4: str) -> int:
    """Returns how many settled rows were new. Nothing read means nothing written.
    Settled rows are upserted. Pending (unsettled) rows are a snapshot: ingest.replace_unsettled drops
    the pending rows this read no longer lists (a pending spend often settles at another amount, e.g. a
    fuel surcharge, under a new id; without this the old pending row stayed as a second row)."""
    rows = to_rows(txns, last4)
    if not rows:
        return 0
    settled = [r for r in rows if r["status"] == "settled"]
    pending = [r for r in rows if r["status"] == "unsettled"]
    n = store.ingest.upsert_rows(store.conn(), account_id, settled) if settled else 0
    # only the pending rows inside the dates this read covered can be judged gone
    store.ingest.replace_unsettled(store.conn(), account_id, pending, since=min(r["date"] for r in rows))
    return n


def _unbilled(card: dict, txns: list[dict] | None) -> str:
    """This cycle's spend that is not on a bill yet, as the page prints money ("₹1,234.50").
    The page's "Total spent" is NOT it: after a bill is generated it equals the bill. Only the rows
    the card page marks Unbilled/Pending count; a page that says there are no transactions in the
    cycle means 0. Returns "" when it cannot be told (rows not read yet)."""
    if card.get("transactionsThisCycle") == "none":
        return "\u20b90"
    if txns is None:
        return ""
    paise = 0
    for t in txns:
        if t.get("status") not in ("Unbilled", "Pending"):
            continue
        if t["direction"] == "debit":
            paise += round(t["amount"] * 100)
        elif not re.search(r"payment", t["merchant"], re.I):      # a refund lowers the spend
            paise -= round(t["amount"] * 100)
    return "\u20b9{:,.2f}".format(max(paise, 0) / 100)


def billing_cycle(name: str, last4: str, folder: Path | None = None) -> str:
    """The day this card's bill closes; the card page does not say. The Platinum card: the 5th (sample,
    2026-11-12). Any other: the day its newest downloaded statement period ends
    ("<last4>-3-9-2026-2-10-2026.csv" ends 2-10-2026). Not known: "" (no next bill date is shown)."""
    if "platinum" in name.lower():
        return "5th of every month"
    ends = []
    for f in (folder or config.OUTPUT_DIR / "statements").glob(f"{last4}-*.csv"):
        parts = f.stem.split("-")
        if len(parts) == 7 and all(p.isdigit() for p in parts):
            ends.append((int(parts[6]), int(parts[5]), int(parts[4])))
    if not ends:
        return ""
    day = max(ends)[2]
    suffix = "th" if 11 <= day % 100 <= 13 else {1: "st", 2: "nd", 3: "rd"}.get(day % 10, "th")
    return f"{day}{suffix} of every month"


def save_card(card: dict, txns: list[dict] | None = None) -> str:
    """`card` is what probe.card_details() read off the page; `txns` the rows read in the same
    run (None before they are read: the unbilled spend is then left blank and a second call
    with the rows fills it). Returns the account id it wrote."""
    last4 = card.get("last4")
    if not last4:
        raise ValueError("the card's last four digits are missing; nothing was saved")

    conn = store.conn()
    account_id = store.ingest.ensure_account(conn, "ICICI", "credit", last4,
                                          network=_network(card.get("cardName")))
    if card.get("cardName"):
        with store.db.write(conn):
            conn.execute("UPDATE accounts SET display_name = ? WHERE id = ? AND display_name IS NULL",
                         (card["cardName"], account_id))

    # The same shape set_card_cycle takes from HDFC (see Model.billParts in the widget):
    #   last_statement_amount / upcoming_payment_due = the generated bill ("Total amount due"),
    #   unbilled_*                                   = spend since the bill closed,
    #   total_outstanding                            = bill + unbilled,
    #   minimum_due                                  = the least the bank accepts (not the due).
    # ICICI prints a credit as "+ \u20b940 C.R.", which card_details() has already turned into -\u20b940.
    billed = card.get("totalDue", "")
    spent = _unbilled(card, txns) if not _is_credit(card) else ""
    outstanding = billed
    if billed and spent:
        paise = (store.ingest.parse_money(billed) or 0) + (store.ingest.parse_money(spent) or 0)
        outstanding = "\u20b9{:,.2f}".format(paise / 100)
    store.ingest.set_card_cycle(conn, account_id, {
        "name": card.get("cardName", ""),
        "total_outstanding": outstanding,
        "upcoming_payment_due": billed,
        "unbilled_amount": spent,
        "unbilled_purchases": spent,
        "billing_cycle": billing_cycle(card.get("cardName", ""), last4),
        "due_text": card.get("dueText", ""),
        "minimum_due": card.get("minimumDue", ""),
        # "NO DUES" only when the page really printed a zero due. A page that printed no
        # figure at all (a new layout) is unknown, never "no dues".
        "payment_status": "" if not billed else ("NO DUES" if _zero(billed) else "AMOUNT DUE"),
        "credit_limit_total": card.get("totalLimit", ""),
        "available_limit": card.get("availableLimit", ""),
        "last_statement_amount": billed,
    })
    return account_id


def _zero(amount: str | None) -> bool:
    return not amount or amount.replace("₹", "").replace(",", "").strip() in ("0", "0.00")


def _is_credit(card: dict) -> bool:
    return str(card.get("spentThisCycle", "")).startswith("-")
