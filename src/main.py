"""Entry point: icici-fetch (or .venv/bin/python -m src.main)

Opens ICICI net banking, waits while you scan the QR with the iMobile
app, reads the credit card's summary and saves it into the shared
transactions database the Transactions widget reads.

What it saves, and what it does not:

  * The card — name, last four, amount due, spend this cycle, limit and
    available limit — as a `card_cycles` row, the same shape the HDFC
    cards use, so the widget shows it in BILLS with no special case.
  * The card's transactions (CURRENT list, every "VIEW MORE" pressed),
    through store.ingest.upsert_rows like every other bank's rows. Upserts
    only. The PAST tab is saved as a page dump for a later iteration.

Two things learnt the hard way and encoded here: never page.goto() an
in-app route once logged in (ICICI ends the session, as HDFC does), and
never click the card page's eye toggle (it unmasks the card number and
asks for an OTP for the privilege).
"""
from __future__ import annotations

import os
import re
import sys
from datetime import datetime

from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import sync_playwright

from . import browser as browser_mod
from . import config, popups, qr, snapshot, statements, store, store_card
from .password_login import MESSAGES as PASSWORD_MESSAGES, password_login
from .guard import ActionNeeded, FetchError, atomic_write_json, dump, fail, mask_digits, run_main
from .probe import (_LOGGED_IN_TEXT, _LOGGED_OUT_URL, _click, _text, card_details, dump_past_tab, load_all_transactions, open_menu, open_qr_tab,
                    date_leaves, wait_for_card_page, wait_for_login, wait_for_transactions)

CARD_MENU = "CARDS"
CARD_ITEM = re.compile(r"credit card", re.I)
# One wording for the one step that needs you, reused every time the code
# is republished so the popup's line does not change under you.
QR_MESSAGE = "Scan the QR with your iMobile app."


STATUS_PATH = config.OUTPUT_DIR / "icici-fetch-status.json"


def write_status(stage: str, message: str = "", qr: str = "", card: str = "", step: str = "") -> None:
    """The progress file the widget's reload button watches, written
    atomically so it never reads a half-written one. Same keys as the
    other three banks': the widget needs no ICICI special case.

    `qr` carries the path to the login code, which the widget shows while
    the stage is qr-ready — the one step that needs you. (It is one of the
    four banks' shared keys, so it keeps that name and shadows the `qr`
    module inside this function; the module is only used outside it.)
    ICICI retires the code on a timer, so this is written again for each
    redrawn one: the widget keys its image cache on `updated`, and would
    otherwise keep showing the first code it was given.
    """
    config.ensure_output_dir()
    atomic_write_json(STATUS_PATH, {
        "stage": stage, "message": message, "qr": qr, "card": card, "step": step,
        "updated": datetime.now().isoformat(timespec="milliseconds"),
    }, mode=0o644)
    print(f"  [{stage}] {message}", flush=True)


def check_transactions(card: dict, txns: list[dict], complete: bool, page_has_dates: bool) -> list[str]:
    """Sanity checks, printed to the run log. A mismatch is a warning in the
    done message, never an error. Also prints up to 10 parsed rows so they
    can be compared with the page."""
    warnings: list[str] = []
    print(f"Transactions read: {len(txns)} (whole cycle read: {'yes' if complete else 'no'})", flush=True)
    for t in txns[:10]:
        signed = -t["amount"] if t["direction"] == "debit" else t["amount"]
        flag = "" if t["sign_certain"] else "  [direction not certain]"
        print(f"  {t['date']}  {t['merchant']}  {signed:+,.2f}  {t['status'] or '?'}{flag}", flush=True)
    if page_has_dates and not txns:
        warnings.append("The page shows transaction dates but none were read.")
    if any(not t["sign_certain"] for t in txns):
        warnings.append("Some rows have an uncertain debit/credit direction.")
    spent = card.get("spentThisCycle", "")
    if txns and spent and not spent.startswith("-"):
        if not complete:
            print("Check: skipped (the whole cycle was not read)", flush=True)
        else:
            total = float(spent.replace("₹", "").replace(",", ""))
            # Spend = debits minus credits such as fuel surcharge refunds. A card payment
            # ("BBPS Payment received") is not spend, so it is left out of the sum.
            debits = sum(t["amount"] for t in txns if t["direction"] == "debit")
            refunds = sum(t["amount"] for t in txns
                          if t["direction"] == "credit" and not re.search(r"payment", t["merchant"], re.I))
            net = debits - refunds
            ok = abs(net - total) <= 0.01
            print(f"Check: {'OK' if ok else 'MISMATCH'}: debits {debits:,.2f} - credits {refunds:,.2f} = {net:,.2f} "
                  f"vs Total spent {total:,.2f}", flush=True)
            if not ok:
                warnings.append(f"Debits minus credits ({net:,.2f}) differ from Total spent ({total:,.2f}).")
    return warnings


# why the password login did not work this run (shown with the QR)
_password_note = [""]


def is_logged_in(page) -> bool:
    """The same test the QR wait uses: off the login page, or the dashboard's words on it."""
    try:
        return not _LOGGED_OUT_URL.search(page.url) or bool(_LOGGED_IN_TEXT.search(page.locator("body").inner_text()))
    except PlaywrightError:
        return False


def logged_in_with_password(page) -> bool:
    """With ICICI_USER_ID and ICICI_PASSWORD in .env: log in on the User ID tab. True when that worked.
    When ICICI asks for a CAPTCHA or an OTP, or refuses the password, the status says so and False sends
    the run to the QR login (the page is reloaded first, so the QR tab starts clean)."""
    if not (config.ICICI_USER_ID and config.ICICI_PASSWORD):
        return False
    if config.env_readable_by_others():
        print("WARNING: .env holds the ICICI password and other users can read it: run chmod 600 .env", file=sys.stderr)
    write_status("logging-in", "Logging in to ICICI with your user ID…")
    state = password_login(page, config.ICICI_USER_ID, config.ICICI_PASSWORD, is_logged_in,
                           save_page=lambda step: dump(page, config.OUTPUT_DIR, step))
    if state == "in":
        print("  logged in with the user ID and password.", flush=True)
        page.wait_for_timeout(2500)  # let the dashboard settle
        return True
    message = PASSWORD_MESSAGES.get(state, PASSWORD_MESSAGES["timeout"])
    _password_note[0] = message
    print(f"  password login: {state}. {message}", flush=True)
    write_status("opening", message)
    page.goto(config.LOGIN_URL, wait_until="domcontentloaded")
    page.wait_for_timeout(4000)
    popups.dismiss(page)
    return False


# --all (or ICICI_ALL=1, the icici-fetch-all command): read every row the card page still lists.
FULL_HISTORY = "--all" in sys.argv[1:] or os.environ.get("ICICI_ALL") == "1"


def run() -> str:
    with sync_playwright() as playwright:
        browser = browser_mod.launch(playwright)
        context, page = browser_mod.new_page(browser)
        page.on("dialog", lambda d: d.dismiss())
        page.set_default_timeout(30_000)

        try:
            # A code left behind by a run that was killed outright is not
            # this run's code: clear it before the status can say qr-ready
            # and point the widget at it.
            qr.forget()
            write_status("opening", "Opening ICICI…")
            page.goto(config.LOGIN_URL, wait_until="domcontentloaded")
            page.wait_for_timeout(4000)
            popups.dismiss(page)
            # The user ID and password from .env first; the QR when they are not set or ICICI wants more.
            why_qr = ""
            if not logged_in_with_password(page):
                why_qr = _password_note[0]
                # Headless there is no window to scan instead: no code, no run.
                if not open_qr_tab(page):
                    fail(page, config.OUTPUT_DIR, "no-qr", "ICICI did not show a login QR")
                qr_message = (why_qr + " " if why_qr else "") + QR_MESSAGE
                write_status("qr-ready", qr_message, qr=str(qr.QR_PATH))
                if not wait_for_login(
                        page,
                        on_qr=lambda path: write_status("qr-ready", qr_message, qr=str(path)),
                        # No qr path, so the popup closes and this line shows
                        # instead: the code ICICI retired cannot be scanned, and
                        # saying so beats leaving it on screen.
                        on_expired=lambda: write_status(
                            "qr-ready", "The login code expired. Fetch again."),
                        on_tick=lambda: popups.dismiss(page)):
                    raise ActionNeeded("The QR was not scanned in time.")

            write_status("reading-card", "Reading the credit card…")
            popups.dismiss(page)
            items = open_menu(page, CARD_MENU)
            target = next((i for i in items if CARD_ITEM.search(i)), None)
            if not target:
                raise FetchError("No credit card entry in the CARDS menu.")
            if not _click(page.get_by_text(re.compile(rf"^\s*{re.escape(target)}\s*$", re.I)), target):
                raise FetchError("Could not open the credit card page.")
            # The page fills in in stages: wait for its content, not for a fixed time.
            if wait_for_card_page(page):
                wait_for_transactions(page)
            popups.dismiss(page)

            text = _text(page)
            card = card_details(text)
            # What the page shows is always written to the run log (digit runs masked) and
            # the page is saved (private, newest 20 kept): when a new card or a new layout
            # leaves figures unread, the page is there to read instead of a guess.
            print("Card page text: " + mask_digits(text[:1500]), flush=True)
            saved = dump(page, config.OUTPUT_DIR, "card-page")
            print(f"(card page saved to output/{saved})", flush=True)
            if not card.get("last4"):
                fail(page, config.OUTPUT_DIR, "card-number", "The credit card page did not show a card number")

            account_id = store_card.save_card(card)
            # --all: press VIEW MORE until the list ends, with no age limit
            txns, complete = (load_all_transactions(page, max_clicks=1000, max_age_days=10**6) if FULL_HISTORY
                              else load_all_transactions(page))
            warnings = check_transactions(card, txns, complete, page_has_dates=bool(date_leaves(page)))
            new = store_card.save_transactions(account_id, txns, card["last4"])
            store_card.save_card(card, txns)        # second write: the unbilled spend, now the rows are known
            history = ""
            if FULL_HISTORY:
                if complete:  # the list ended by itself: every row the page gives is saved
                    first = store.ingest.mark_full_history(store.conn(), account_id)
                    history = f" Full history from {first}." if first else ""
                else:
                    history = " Full history NOT complete: the list did not reach its end."
            past, why = dump_past_tab(page, dump, config.OUTPUT_DIR)
            past_note = (f"PAST tab saved (output/{past})." if past else f"PAST tab not saved ({why}).")
            print(f"({past_note})", flush=True)
            print(f"Unique transactions read: {len(txns)} ({new} new). {past_note}", flush=True)

            due = card.get("totalDue", "?")
            limit = card.get("totalLimit", "?")
            missing = [k for k in ("totalDue", "totalLimit", "availableLimit") if not card.get(k)]
            note = (f" Not read: {', '.join(missing)}. The page text is in the run log and the page is saved in "
                    "output/debug/.") if missing else ""
            warn = (" Warning: " + " ".join(warnings)) if warnings else ""
            # Last: page dumps for readers not written yet. Never raises.
            snap_note = " " + snapshot.snapshot(page, dump, config.OUTPUT_DIR)
            # The snapshot downloads every past statement CSV it does not have yet
            # (src/statements.py); all of them on disk are saved here.
            read, fresh = statements.save_all(account_id, card["last4"], config.OUTPUT_DIR / "statements")
            if read:
                snap_note += f" Statements: {read} rows ({fresh} new)."
            return (f"ICICI: {card.get('cardName', 'card')} ••{card['last4']} — "
                    f"{due} due, limit {limit}, {len(txns)} unique transactions read ({new} new). {past_note}{history}{note}{warn}{snap_note}")
        finally:
            # The login code is a credential: it goes whether the run
            # succeeded, failed or was cancelled.
            qr.forget()
            for closer in (context.close, browser.close):
                try:
                    closer()
                except PlaywrightError:
                    pass


if __name__ == "__main__":
    sys.exit(run_main(run, write_status, "ICICI", config.OUTPUT_DIR))
