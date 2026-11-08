"""Tests for the ICICI card page: the new Platinum card's text, the
transaction rows read off the DOM, and what is stored."""
import sys
from datetime import date
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from src import probe, store, store_card  # noqa: E402
from src.main import check_transactions  # noqa: E402
from src.probe import assign_years, card_details, parse_row, read_transactions  # noqa: E402

NEW_CARD_TEXT = (
    "Ask iPal Call Us 1800 1080 View Demo SAMPLE OVERVIEW ACCOUNTS PAYMENT & TRANSFER "
    "DEPOSITS CARDS LOANS INVESTMENTS INSURANCE CUSTOMER SERVICE Platinum ICICI Bank VISA -8808 ₹ 0 "
    "Min amount due ₹0 Pay Now SAMPLE N OWNER 4000 **** **** 8808 EXP **** CVV *** SET PIN "
    "STATEMENTS PDF XLS DOWNLOAD CURRENT PAST EMI STATUS Billing cycle (13 Oct - 8 Nov) Credits Received "
    "THE PAPER KITCHEN -... Billed • Rewards:+ 4 7 Nov ₹410 "
    "CARD ANALYSIS Total spent ₹11,596.81 Total amount due ₹0 "
    "Available credit limit ₹1,38,403.19 MODIFY YOUR CARD LIMIT ₹1,50,000 TOTAL CARD LIMIT"
)


def test_new_card_page_text():
    card = card_details(NEW_CARD_TEXT)
    assert card["cardName"] == "Platinum ICICI Bank VISA"
    assert card["last4"] == "8808"
    assert card["number"] == "4000 **** **** 8808"
    assert card["holder"] == "SAMPLE N OWNER"
    assert card["totalDue"] == "₹0"
    assert card["minimumDue"] == "₹0"
    assert card["spentThisCycle"] == "₹11,596.81"
    assert card["availableLimit"] == "₹1,38,403.19"
    assert card["totalLimit"] == "₹1,50,000"


def test_truncated_chip_name_and_old_layout():
    card = card_details("CUSTOMER SERVICE Platinum ... -8808 ₹ 0 Min amount due ₹0")
    assert (card["cardName"], card["last4"]) == ("Platinum", "8808")
    card = card_details("CUSTOMER SERVICE Platinum… -8808 ₹0")
    assert (card["cardName"], card["last4"]) == ("Platinum", "8808")
    old = card_details("INSURANCE CUSTOMER SERVICE Classic RuPay -7707 ₹ 0")
    assert (old["cardName"], old["last4"]) == ("Classic RuPay", "7707")


def test_year_inference():
    today = date(2026, 11, 8)
    got = assign_years(["7 Nov", "6 Nov", "27 Oct", "3 Jan", "30 Dec", "5 Dec"], today)
    assert [d.isoformat() for d in got] == ["2026-11-07", "2026-11-06", "2026-10-27", "2026-01-03",
                                            "2025-12-30", "2025-12-05"]
    # first row ahead of today is last year's
    assert assign_years(["20 Dec"], today)[0] == date(2025, 12, 20)


FIXTURE = """<html><body><div class="list">
<div class="r"><i></i><div><div>THE PAPER KITCHEN -...</div><div>Billed • Rewards:+ 4</div></div>
  <div><span>7 Nov</span><span style="color: rgb(220, 38, 38)">₹410</span></div></div>
<div class="r"><i></i><div><div>BBPS Payment received</div><div>Received • Rewards: 0</div></div>
  <div><span>27 Oct</span><span style="color: rgb(22, 163, 74)">₹14,213.46</span></div></div>
<div class="r"><i></i><div><div>SAMPLE MART HYPER MARKE</div><div>Billed • Rewards:+ 15</div></div>
  <div><span>3 Jan</span><span style="color: rgb(220, 38, 38)">₹1,452</span></div></div>
</div></body></html>"""


@pytest.fixture(scope="module")
def page():
    from playwright.sync_api import sync_playwright
    with sync_playwright() as p:
        browser = p.chromium.launch()
        pg = browser.new_page()
        pg.set_content(FIXTURE)
        yield pg
        browser.close()


def test_read_transactions_colour_direction_and_years(page):
    rows = read_transactions(page, today=date(2026, 11, 8))
    assert [(r["merchant"], r["date"], r["amount"], r["direction"]) for r in rows] == [
        ("THE PAPER KITCHEN", "2026-11-07", 410.0, "debit"),
        ("BBPS Payment received", "2026-10-27", 14213.46, "credit"),
        ("SAMPLE MART HYPER MARKE", "2026-01-03", 1452.0, "debit"),
    ]
    assert all(r["sign_certain"] for r in rows)
    assert (rows[0]["status"], rows[0]["rewards"], rows[1]["status"], rows[1]["rewards"]) == ("Billed", 4, "Received", 0)


def test_disagreeing_signals_are_flagged_and_the_status_decides():
    raw = {"date": "7 Nov", "lines": ["ACME PAYMENT", "Billed • Rewards:+ 1", "7 Nov", "₹50"],
           "color": "rgb(220, 38, 38)"}
    row = parse_row(raw)
    assert row["direction"] == "debit" and row["sign_certain"] is False


def _txn(merchant, amount, direction="debit", date_="2026-11-07", status="Billed"):
    return {"merchant": merchant, "amount": amount, "direction": direction, "date": date_,
            "status": status, "sign_certain": True}


def test_ids_are_stable_signed_and_count_repeats():
    rows = store_card.to_rows([_txn("TEA PLACE", 245), _txn("TEA PLACE", 245),
                               _txn("BBPS Payment received", 100, "credit", status="Received"),
                               _txn("HOLD", 5, status="Unbilled")], "8808")
    again = store_card.to_rows([_txn("TEA PLACE", 245), _txn("TEA PLACE", 245)], "8808")
    assert rows[0]["id"] == again[0]["id"] and rows[1]["id"] == again[1]["id"]
    assert rows[0]["id"] != rows[1]["id"] and rows[0]["id"].startswith("icici-") and len(rows[0]["id"]) == 6 + 16
    assert (rows[0]["amount"], rows[2]["amount"]) == (-245, 100)
    assert (rows[0]["status"], rows[3]["status"]) == ("settled", "unsettled")
    assert rows[0]["currency"] == "INR"


def test_save_card_and_rows_into_a_temp_db(tmp_path, monkeypatch):
    conn = store.db.connect(tmp_path / "t.db")
    monkeypatch.setattr(store, "_conn", conn)
    card = card_details(NEW_CARD_TEXT)
    aid = store_card.save_card(card)
    txns = [_txn("THE PAPER KITCHEN", 410), _txn("BBPS Payment received", 14213.46, "credit", "2026-10-27", "Received")]
    assert store_card.save_transactions(aid, txns, "8808") == 2
    assert store_card.save_transactions(aid, txns, "8808") == 0      # second run: nothing new
    assert store_card.save_transactions(aid, [], "8808") == 0        # empty read erases nothing
    amounts = sorted(r[0] for r in conn.execute("SELECT amount_paise FROM transactions WHERE account_id = ?", (aid,)))
    assert amounts == [-41000, 1421346]
    cyc = conn.execute("SELECT * FROM card_cycles WHERE account_id = ?", (aid,)).fetchone()
    assert cyc["credit_limit_paise"] == 15000000 and cyc["unbilled_paise"] == 1159681
    assert cyc["payment_status"] == "NO DUES"


def test_check_transactions_sum_and_warnings(capsys):
    card = {"spentThisCycle": "₹655.00"}
    assert check_transactions(card, [_txn("A", 410), _txn("B", 245)], True, True) == []
    assert "differ" in " ".join(check_transactions(card, [_txn("A", 410)], True, True))
    assert check_transactions(card, [_txn("A", 410)], False, True) == []   # partial read: no sum check
    assert check_transactions(card, [], True, True)                          # dates on page, none read
    assert "Transactions read: 0" in capsys.readouterr().out
