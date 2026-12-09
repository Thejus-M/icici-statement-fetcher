"""Every card in the pill row is read, and an open card the user ID login does not show gets the QR login
(2026-12-09: the user ID login showed only Classic ••7707; the Platinum card ••8808 went unread)."""
import sys
from pathlib import Path

import pytest
from playwright.sync_api import sync_playwright

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from src import main, store  # noqa: E402

PAGE = """<html><body>
<div id="cardPillContainer">
  <div class="pill active" onclick="show('Platinum ICICI Bank VISA', '8808')"><p class="card-name" title="Platinum ICICI Bank VISA-8808">Amazon</p></div>
  <div class="pill" onclick="show('Classic RuPay', '7707')"><p class="card-name" title="Classic RuPay-7707">Classic</p></div>
  <div class="eyeArea">eye</div>
</div>
<div id="card">Platinum ICICI Bank VISA -8808 Total amount due ₹0 4000 **** **** 8808</div>
<script>function show(n, d) { document.getElementById('card').innerText = n + ' -' + d + ' Total amount due ₹0 4000 **** **** ' + d }</script>
</body></html>"""


@pytest.fixture(scope="module")
def browser():
    with sync_playwright() as p:
        b = p.chromium.launch(headless=True)
        yield b
        b.close()


def test_the_pill_row_lists_every_card_and_a_click_shows_it(browser, monkeypatch):
    monkeypatch.setattr(main, "wait_for_transactions", lambda page: None)
    page = browser.new_page()
    page.set_content(PAGE)
    assert main.card_pills(page) == ["8808", "7707"]
    main.show_card(page, 1)
    assert "Classic RuPay -7707" in page.locator("#card").inner_text()
    page.close()


def test_an_open_card_not_on_the_page_is_left_for_the_qr_login(tmp_path, monkeypatch):
    conn = store.db.connect(tmp_path / "t.db")
    monkeypatch.setattr(store, "_conn", conn)
    for last4 in ("7707", "8808"):
        store.ingest.ensure_account(conn, "ICICI", "credit", last4)
    assert main.open_cards_not_read({"7707"}) == ["8808"]
    assert main.open_cards_not_read({"7707", "8808"}) == []
    with store.db.write(conn):
        conn.execute("UPDATE accounts SET closed_at = '2026-12-05' WHERE last4 = '8808'")
    assert main.open_cards_not_read({"7707"}) == []          # a closed card: no QR asked for
