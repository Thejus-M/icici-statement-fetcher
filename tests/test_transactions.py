"""Tests for the ICICI card page: the new Platinum card's text, the
transaction rows read off the DOM, and what is stored."""
import json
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
    # no rows read yet: the unbilled spend is unknown, never the page's "Total spent" (that is the bill)
    assert cyc["credit_limit_paise"] == 15000000 and cyc["unbilled_paise"] is None
    assert cyc["payment_status"] == "NO DUES"
    # with the rows: only the Unbilled ones count, a refund lowers the spend
    store_card.save_card(card, [_txn("TEA PLACE", 245, status="Unbilled"), _txn("ZOMATO", 790.5, status="Unbilled"),
                                _txn("ZOMATO", 100, "credit", status="Unbilled"), _txn("THE PAPER KITCHEN", 410)])
    cyc = conn.execute("SELECT * FROM card_cycles WHERE account_id = ?", (aid,)).fetchone()
    assert cyc["unbilled_paise"] == 23500 + 80050 - 10000


def test_check_transactions_sum_and_warnings(capsys):
    card = {"spentThisCycle": "₹655.00"}
    assert check_transactions(card, [_txn("A", 410), _txn("B", 245)], True, True) == []
    assert "differ" in " ".join(check_transactions(card, [_txn("A", 410)], True, True))
    assert check_transactions(card, [_txn("A", 410)], False, True) == []   # partial read: no sum check
    assert check_transactions(card, [], True, True)                          # dates on page, none read
    assert "Transactions read: 0" in capsys.readouterr().out


# --- the three-pass DOM, offline ------------------------------------------------

_FULL = [  # (date text, name shown at first, full name, amount, credit?)
    ("7 Nov", "THE PAPER KITCHEN -...", "THE PAPER KITCHEN -Sampletownia", "410", False),
    ("6 Nov", "TEA PLACE -...", "TEA PLACE -EXAMPLETOWNIA", "245", False),
    ("2 Nov", "FLIPKART INTERNET PVT L -...", "FLIPKART INTERNET PVT L -BANGALORE", "3,905", False),
    ("27 Oct", "SAMPLE MART HYPER MARKE -...", "SAMPLE MART HYPER MARKE -Exampletownia", "1,452", False),
    ("27 Oct", "BBPS Payment received", "BBPS Payment received", "14,213.46", True),
    ("25 Oct", "AMAZON PAY -...", "AMAZON PAY -MUMBAI", "1,100", False),
    ("24 Oct", "FUEL SURCHARGES -...", "FUEL SURCHARGES -REVERSAL", "20.87", True),
    ("23 Oct", "ZOMATO -...", "ZOMATO -GURGAON", "790.50", False),
    ("22 Oct", "UBER -...", "UBER -BANGALORE", "750", False),
    ("21 Oct", "IRCTC -...", "IRCTC -NEW DELHI", "500", False),
    ("20 Oct", "SWIGGY -...", "SWIGGY -BANGALORE", "400", False),
    ("20 Oct", "SWIGGY -...", "SWIGGY -BANGALORE", "400", False),   # a genuine identical pair
    ("19 Oct", "NETFLIX -...", "NETFLIX -MUMBAI", "500.18", False),
    ("18 Oct", "SPOTIFY -...", "SPOTIFY -STOCKHOLM", "350", False),
    ("17 Oct", "BOOKMYSHOW -...", "BOOKMYSHOW -MUMBAI", "300", False),
    ("17 Oct", "CHAIPOINT -...", "CHAIPOINT -KOCHI", "515.00", False),
]


def _row_html(d, name, amount, credit):
    colour = "rgb(22, 163, 74)" if credit else "rgb(220, 38, 38)"
    status = "Received" if credit else "Billed"
    return (f'<div class="r"><div><div>{name}</div><div>{status} • Rewards: 0</div></div>'
            f'<div><span>{d}</span><span style="color: {colour}">₹{amount}</span></div></div>')


def _three_pass_html(clicks_repeat=True):
    short = "".join(_row_html(d, n, a, c) for d, n, _, a, c in _FULL[:5])
    full = "".join(_row_html(d, f, a, c) for d, _, f, a, c in _FULL)
    return f"""<html><body><div id="list">{short}</div>
<div id="hidden" style="display:none">{full}</div>
<div class="viewMoreTransaction"><button id="more">VIEW MORE TRANSACTIONS</button></div>
<script>
window.clicks = 0;
document.getElementById('more').addEventListener('click', () => {{
  window.clicks = (window.clicks || 0) + 1;
  document.getElementById('list').insertAdjacentHTML('beforeend', {json.dumps(full)});
}});
</script></body></html>"""


def test_dedupe_passes_multiset_union():
    def r(d, name, amt=10.0, direction="debit"):
        return {"date_text": d, "merchant": name, "amount": amt, "direction": direction}
    first = [r("7 Nov", "ALPHA SHOPPING"), r("6 Nov", "BRAVO SHOPPING")]
    full = [r("7 Nov", "ALPHA SHOPPING -Place"), r("6 Nov", "BRAVO SHOPPING"), r("5 Nov", "CHARLIE SHOPPING"), r("5 Nov", "CHARLIE SHOPPING")]
    out = probe.dedupe_passes(first + full + full)
    assert [(x["date_text"], x["merchant"]) for x in out] == [
        ("7 Nov", "ALPHA SHOPPING -Place"), ("6 Nov", "BRAVO SHOPPING"), ("5 Nov", "CHARLIE SHOPPING"), ("5 Nov", "CHARLIE SHOPPING")]
    # two identical rows at the very top are genuine, not a new pass
    top = [r("7 Nov", "X"), r("7 Nov", "X"), r("6 Nov", "Y")]
    assert len(probe.dedupe_passes(top)) == 3
    assert probe.dedupe_passes([]) == []


def test_three_pass_dom_gives_16_rows_in_2026(page):
    page.set_content(_three_pass_html())
    page.click("#more")
    page.click("#more")                       # DOM now holds 5 + 16 + 16 rows
    rows = read_transactions(page, today=date(2026, 11, 8))
    assert len(rows) == 16
    assert all(r["date"].startswith("2026-") for r in rows)
    assert rows[0]["merchant"] == "THE PAPER KITCHEN -Sampletownia"
    assert sum(r["merchant"].startswith("SWIGGY") for r in rows) == 2


def test_load_all_stops_when_unique_count_does_not_grow(page, capsys):
    page.set_content(_three_pass_html())
    rows, complete = probe.load_all_transactions(page)
    assert len(rows) == 16 and all(r["date"].startswith("2026-") for r in rows)
    assert page.evaluate("window.clicks") == 2     # second press added nothing: no third
    assert complete is False                              # the button never went
    txns = [r for r in rows]
    card = {"spentThisCycle": "₹11,596.81"}
    assert check_transactions(card, txns, True, True) == []
    assert "Check: OK" in capsys.readouterr().out
    warn = check_transactions({"spentThisCycle": "₹1,000.00"}, txns, True, True)
    assert warn and "differ" in warn[0]


def test_old_rows_get_a_log_line(page, capsys):
    page.set_content(_three_pass_html())
    read_transactions(page, today=date(2026, 11, 8), max_age_days=10)
    assert "days old" in capsys.readouterr().out


PAST_HTML = """<html><body><div class="statementContainer"><div class="tabbarContainer"><ul class="tabbar">
<li class="tabItem" id="cur">Current</li><li class="tabItem" id="past">Past</li><li class="tabItem">EMI Status</li></ul></div>
<div class="tabContent"><div class="current">Billing cycle 13 Oct</div></div></div>
<script>
document.getElementById('past').addEventListener('click', () => {
  document.querySelector('.tabContent').innerHTML =
    '<div class="past"><div class="pastRow"><span>Oct 2026</span><button>Download</button></div></div>'; });
document.getElementById('cur').addEventListener('click', () => {
  document.querySelector('.tabContent').innerHTML = '<div class="current">Billing cycle 13 Oct</div>'; });
</script></body></html>"""


def test_past_tab_opens_saves_and_lists(page, tmp_path, capsys):
    page.set_content(PAST_HTML)
    saved_calls = []
    saved, why = probe.dump_past_tab(page, lambda pg, d, step: saved_calls.append(step) or "debug/x.html", tmp_path)
    out = capsys.readouterr().out
    assert saved == "debug/x.html" and why == "" and saved_calls == ["card-page-past"]
    assert "PAST tab text" in out and "PAST tab outline" in out
    assert "period: Oct 2026" in out and "download: Download" in out
    assert "Billing cycle" in page.inner_text("div.tabContent")      # back on CURRENT


def test_past_tab_missing_gives_a_reason(page, tmp_path):
    page.set_content("<html><body><div class='tabContent'>x</div></body></html>")
    saved, why = probe.dump_past_tab(page, lambda *a: "x", tmp_path)
    assert saved is None and "no PAST tab" in why


def test_minimum_due_is_not_read_as_the_total_due():
    text = ("Platinum ... -8808 ₹17,245.50 DUE IN 17 days Nov 30, 2026 Min amount due ₹862 Pay Now "
            "CARD ANALYSIS Total spent ₹17,245.50 Total amount due ₹17,245.50 Available credit limit ₹1,32,754.50 "
            "You have no transactions in this billing cycle.")
    card = card_details(text)
    assert card["totalDue"] == "₹17,245.50"
    assert card["minimumDue"] == "₹862"
    assert card["dueText"] == "Due on 30 Nov 2026"
    assert card["transactionsThisCycle"] == "none"
    # the same figures with the minimum printed after the total
    swapped = card_details("Total amount due ₹17,245.50 Min amount due ₹862")
    assert (swapped["totalDue"], swapped["minimumDue"]) == ("₹17,245.50", "₹862")
