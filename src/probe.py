"""Step one for ICICI: open the login page, wait while you scan the QR with
the iMobile app, then save everything the landing page shows.

    cd ~/Work/icici-statement-fetcher && .venv/bin/python -m src.probe

Nothing is scraped into the database yet and nothing is guessed. This run
exists to capture real markup — the same way the HDFC, Axis and SBI
fetchers were written — so the selectors that follow are written against
what the site actually serves rather than against an assumption.

What it leaves in output/:

  qr.png                            the login code, redrawn for the
                                    widget and deleted again once the
                                    run ends
  landing.html / landing.png        the page right after login
  landing.txt                       its visible text, for reading quickly
  <slug>.html / <slug>.png          the same for each page it then opens
  probe-summary.json                headings, amounts, account-looking
                                    numbers and every link it found, with
                                    the selector that reaches each one

Your account data is in those files, so output/ is git-ignored. Delete it
when you are done sharing anything from it.
"""
from __future__ import annotations

import json
import os
import re
import sys
import time
from collections import Counter
from collections.abc import Callable
from datetime import date
from pathlib import Path

from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import TimeoutError as PlaywrightTimeoutError
from playwright.sync_api import sync_playwright

from . import browser as browser_mod
from . import config, popups, qr
from .guard import read_line

# Login is done when the page stops being the login page. Checked against
# the URL and against the text, because a bank's SPA often keeps the URL
# while swapping the whole view.
_LOGGED_OUT_URL = re.compile(r"login|signin|sign-in", re.I)
_LOGGED_IN_TEXT = re.compile(r"log ?out|sign ?out|dashboard|my accounts|account summary", re.I)

_AMOUNT = re.compile(r"(?:₹|INR|Rs\.?)\s?[\d,]+(?:\.\d{2})?")
# A savings account number or a masked card: long digit runs, or digits
# behind asterisks.
_ACCOUNT_LIKE = re.compile(r"(?:[Xx*•]{2,}\s?\d{3,})|(?:\b\d{9,18}\b)")

_INTERESTING_LINK = re.compile(
    r"statement|transaction|account|balance|detail|history|download|card", re.I)

# The login page opens on the User ID tab; the QR is only drawn once its
# own tab is selected, into a <canvas>. Confirmed live: the tabs are
# <button class="tab-btn" data-tts="User ID" | "Mobile No" | "QR code">.
_QR_TAB = "button.tab-btn[data-tts='QR code']"
_QR_CANVAS = "canvas"
# How often the canvas is re-screenshotted while waiting for the scan.
# ICICI replaces the code every 30 seconds, so this is about noticing a
# redraw quickly, not about keeping up with one.
_QR_POLL_S = 2.0
# After about four codes (90-120 seconds, measured) ICICI removes the
# canvas altogether: no refresh button, no "expired" message, just the QR
# tab sitting empty. Clicking the tab again sometimes starts a fresh run of
# codes — it did once out of four live runs, and the others found no canvas
# at all 8 seconds after the click — so the wait tries this many times and
# then tells the widget the code is dead rather than leaving a retired one
# in the popup.
_QR_REVIVALS = 3
# How many seconds to keep screenshotting after a revival click before
# giving up on it: the component redraws asynchronously.
_QR_REVIVAL_TRIES = 8


def _slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")[:40] or "page"


def _text(page) -> str:
    """The page's visible text, or "" if the page has gone (the site closes
    it on us often enough that every caller has to cope)."""
    try:
        return " ".join(page.locator("body").inner_text().split())
    except PlaywrightError:
        return ""


def _save(page, name: str) -> dict:
    """HTML, a full-page screenshot and the visible text of one page."""
    config.ensure_output_dir()
    base = config.OUTPUT_DIR / name
    saved = {"url": page.url if not page.is_closed() else ""}
    for suffix, produce in ((".html", page.content), ("-dom.html", lambda: _deep_html(page))):
        try:
            (config.OUTPUT_DIR / f"{name}{suffix}").write_text(produce(), encoding="utf-8")
            saved[suffix.strip(".-")] = f"{name}{suffix}"
        except PlaywrightError as exc:
            print(f"  could not save {suffix}: {str(exc).splitlines()[0][:80]}", file=sys.stderr)
    try:
        page.screenshot(path=str(base.with_suffix(".png")), full_page=True)
        saved["png"] = base.with_suffix(".png").name
    except PlaywrightError as exc:
        print(f"  could not screenshot: {exc}", file=sys.stderr)
    text = _text(page)
    if text:
        base.with_suffix(".txt").write_text(text, encoding="utf-8")
        saved["txt"] = base.with_suffix(".txt").name
        saved["amounts"] = sorted(set(_AMOUNT.findall(text)))[:40]
        saved["accountLike"] = sorted(set(_ACCOUNT_LIKE.findall(text)))[:20]
    return saved


def _headings(page) -> list[str]:
    try:
        return [h for h in page.locator("h1, h2, h3, [role=heading]").all_inner_texts()
                if h.strip()][:30]
    except PlaywrightError:
        return []


def _links(page) -> list[dict]:
    """Every link and button worth clicking next, with how to reach it."""
    try:
        found = page.locator("a, button, [role=button], [role=tab], [role=menuitem]").evaluate_all(
            """els => els.map(e => ({
                 text: (e.innerText || e.getAttribute('aria-label') || '').trim().slice(0, 60),
                 href: e.getAttribute('href') || '',
                 id: e.id || '',
                 testid: e.getAttribute('data-testid') || e.getAttribute('data-test') || '',
                 tag: e.tagName.toLowerCase()
               })).filter(e => e.text)""")
    except PlaywrightError:
        return []
    seen, out = set(), []
    for item in found:
        key = (item["text"], item["href"])
        if key in seen or not _INTERESTING_LINK.search(item["text"] + " " + item["href"]):
            continue
        seen.add(key)
        item["selector"] = (f"#{item['id']}" if item["id"]
                            else f"[data-testid='{item['testid']}']" if item["testid"]
                            else f"{item['tag']}:has-text(\"{item['text'][:30]}\")")
        out.append(item)
    return out[:60]


def capture_qr(page) -> bytes:
    """The QR canvas as PNG bytes, or b"" once it has gone (login done, the
    page navigating, the canvas detached). Never raises: the wait loop asks
    for this every couple of seconds and a missed screenshot is not a
    failed login."""
    try:
        canvas = page.locator(_QR_CANVAS).first
        if not canvas.count():
            return b""
        return canvas.screenshot(timeout=5000)
    except (PlaywrightError, PlaywrightTimeoutError):
        return b""


def _ask_for_a_new_code(page) -> bytes:
    """Re-selects the QR tab, which makes ICICI draw codes again after it
    has given up, and returns the new canvas (b"" if nothing came back).

    The canvas is screenshotted again each second rather than waited for
    with wait_for_selector: on a live page the visibility wait timed out
    while a plain screenshot a second or two after the click returned the
    new code."""
    try:
        tab = page.locator(_QR_TAB)
        if not tab.count():
            return b""
        _click(tab, "the QR tab")
        for attempt in range(_QR_REVIVAL_TRIES):
            page.wait_for_timeout(1000)
            shot = capture_qr(page)
            if shot:
                return shot
            if attempt == _QR_REVIVAL_TRIES - 1:
                print(f"      (nothing drawn {_QR_REVIVAL_TRIES}s after the click; "
                      f"{page.locator(_QR_CANVAS).count()} canvas element(s) on the page)",
                      flush=True)
    except (PlaywrightError, PlaywrightTimeoutError):
        pass
    return b""


def open_qr_tab(page, tries: int = 3, pause_ms: int = 3000) -> bool:
    """open_qr_tab_once, a few times: headless there is no window to fall
    back on, so a slow first draw must not end the run."""
    for attempt in range(tries):
        if open_qr_tab_once(page):
            return True
        if attempt < tries - 1:
            print(f"  no QR yet; trying again ({attempt + 2} of {tries}).", flush=True)
            page.wait_for_timeout(pause_ms)
    return False


def open_qr_tab_once(page) -> bool:
    """Switches the login form to its QR tab and publishes the code for the
    widget as output/qr.png (see qr.publish). False when the tab or the code
    never appeared — the run can still go on, you just log in whichever way
    the page offers."""
    tab = page.locator(_QR_TAB)
    if tab.count() == 0:
        tab = page.get_by_text("QR Code", exact=True)
    if tab.count() == 0:
        print("  no QR tab on this page; log in whichever way it offers.", flush=True)
        return False
    try:
        tab.first.click(timeout=10_000)
        page.wait_for_selector(_QR_CANVAS, state="visible", timeout=20_000)
        page.wait_for_timeout(1200)  # let it finish drawing
        if qr.publish(capture_qr(page)) is None:
            print("  the QR tab opened but its canvas screenshotted blank.", flush=True)
            return False
        print(f"  QR shown, and published for the widget as {qr.QR_PATH}", flush=True)
        return True
    except (PlaywrightError, PlaywrightTimeoutError) as exc:
        print(f"  could not open the QR tab: {str(exc).splitlines()[0][:90]}", flush=True)
        return False


# --- what the first live run taught us ---------------------------------
#
# * The nav reads ACCOUNTS on screen but the markup says "Accounts": the
#   uppercase is CSS, and innerText returns rendered text. Match nav items
#   case-insensitively, never against the saved HTML's casing.
# * The top nav items are **menus**, not links: clicking ACCOUNTS only
#   opens a submenu, whose items ("Bank Accounts" …) are not in the markup
#   until it is open, and the thing worth opening is inside it.
# * page.content() on the overview is ~10 MB of inline CSS and JS, which is
#   unreadable. Each page is also saved as a tag/attribute/text
#   serialisation about 500x smaller (and that walker descends into shadow
#   roots, should this app ever grow any).
# * **Going back kills the session** — the first run lost the browser to a
#   page.go_back(), exactly as HDFC does. This one never goes back: it
#   returns to the overview by clicking OVERVIEW, and stops cleanly if the
#   page dies.
# * Balances are masked ("PORTFOLIO VALUE Rs •••") until an eye toggle is
#   clicked.
# * The nav is a **sidenav rendered twice** — a desktop copy and a tablet
#   one (#sidenav / #sidenavNew, #menu-logo-tablet) — so a plain text match
#   finds the hidden copy first and every click times out waiting for it to
#   become visible. Each menu item therefore appeared twice in the second
#   run's listing. Always take the visible match.
# * Its items are bare <a> with neither href nor routerlink: Angular routes
#   them in JS, so there is no URL to navigate to directly, and a click is
#   the only way in. When Playwright refuses one (an overlay, a transition)
#   the element's own .click() is dispatched instead, the same trick the
#   HDFC fetcher uses for its sticky header.

_REVEAL = "[class*=eye i], [aria-label*='show' i], [aria-label*='unmask' i]"

# NEVER page.goto() an in-app route once logged in. The fourth live run
# did exactly that and lost the session on the first one: /bank-account
# bounced to /login-page and everything after it to /session-expire. ICICI
# behaves like HDFC — only real in-app clicks are allowed, so the sidenav
# is the way in, hidden twin and all.
#
# This profile holds one credit card and no linked bank account (that run's
# /bank-account page offered "LINK SAVINGS ACCOUNT", and the overview reads
# "WHAT I HAVE Rs 0.00"), so the probe spends its one surviving session on
# the card.
_ROUTES = [
    ("CARDS", re.compile(r"credit card|card detail", re.I)),
]

# On the credit-card page: the statement tabs, and the downloads beside
# them. A statement file is a better transaction source than scraping a
# table, if the site will hand one over.
# Whitespace around the label is not normalised for a regex match, and
# "CURRENT" sits in the markup with plenty of it.
_CARD_TABS = [re.compile(r"^\s*current\s*$", re.I), re.compile(r"^\s*past\s*$", re.I),
              re.compile(r"^\s*status\s*$", re.I)]
_DOWNLOADS = [re.compile(r"^\s*xls\s*$", re.I), re.compile(r"^\s*pdf\s*$", re.I)]
_QUICK_LINKS = [re.compile(r"^view statement$", re.I)]

# A small, readable serialisation of the DOM: tags, attributes and text,
# without the megabytes of inline CSS page.content() carries. Descends into
# shadow roots too, which page.content() would drop.
_DEEP_HTML_JS = """() => {
  const walk = (node) => {
    let out = '';
    for (const child of node.children || []) {
      const tag = child.tagName.toLowerCase();
      const attrs = [...child.attributes].map(a => ` ${a.name}="${a.value}"`).join('');
      out += `<${tag}${attrs}>`;
      if (child.shadowRoot) out += `<!--shadow-->${walk(child.shadowRoot)}<!--/shadow-->`;
      out += walk(child) || child.textContent || '';
      out += `</${tag}>`;
    }
    return out;
  };
  return walk(document.body);
}"""


def _deep_html(page) -> str:
    return page.evaluate(_DEEP_HTML_JS)


def reveal_amounts(page) -> int:
    """Clicks the overview's mask toggle, so a capture holds figures rather
    than "Rs •••". Returns how many it clicked.

    Never on the card page: the eye there unmasks the card number and
    expiry, which is what was triggering ICICI's OTP on every run — an OTP
    for data we do not want and do not store. The card page shows its
    amounts unmasked anyway.
    """
    if "credit-card" in page.url or "card" in page.url:
        return 0
    clicked = 0
    try:
        toggles = page.locator(_REVEAL)
        for i in range(min(toggles.count(), 8)):
            try:
                toggles.nth(i).click(timeout=2500)
                clicked += 1
                page.wait_for_timeout(300)
            except (PlaywrightError, PlaywrightTimeoutError):
                continue
    except PlaywrightError:
        pass
    return clicked


def _visible(locator):
    """The visible match, falling back to the first — the sidenav exists
    twice over, and the hidden copy is the one text matching finds."""
    try:
        shown = locator.locator("visible=true")
        if shown.count():
            return shown.first
    except PlaywrightError:
        pass
    return locator.first


def _click(locator, what: str) -> bool:
    """Click, and if Playwright will not (hidden, covered, mid-animation),
    dispatch the element's own click. Returns whether either worked."""
    target = _visible(locator)
    try:
        target.scroll_into_view_if_needed(timeout=3000)
    except (PlaywrightError, PlaywrightTimeoutError):
        pass
    try:
        target.click(timeout=6000)
        return True
    except (PlaywrightError, PlaywrightTimeoutError) as exc:
        print(f"    click refused ({str(exc).splitlines()[0][:60]}); closing popups and trying again",
              flush=True)
    # Most refusals are a modal over the page: close it and click for real.
    if popups.dismiss(target.page):
        try:
            target.click(timeout=6000)
            return True
        except (PlaywrightError, PlaywrightTimeoutError):
            pass
    print("    dispatching the click directly", flush=True)
    try:
        target.evaluate("el => el.click()")
        return True
    except PlaywrightError as exc:
        print(f"    could not click {what}: {str(exc).splitlines()[0][:70]}", flush=True)
        return False


def _menu_items(page) -> list:
    try:
        items = page.locator("[role=menuitem], [role=menu] a, .dropdown a, .submenu a, "
                             "[class*=menu i] a, [class*=dropdown i] a").all_inner_texts()
    except PlaywrightError:
        return []
    return [" ".join(i.split()) for i in items if i.strip()][:40]


def open_menu(page, label: str) -> list:
    """Opens a top-nav menu (hover first: several only open that way) and
    returns the items it revealed."""
    try:
        # innerText is the rendered text, so "Accounts" in the markup
        # arrives here as "ACCOUNTS"; match either.
        nav = page.get_by_text(re.compile(rf"^{re.escape(label)}$", re.I))
        if nav.count() == 0:
            return []
        shown = _visible(nav)
        try:
            shown.hover(timeout=5000)
            page.wait_for_timeout(700)
        except (PlaywrightError, PlaywrightTimeoutError):
            pass
        items = _menu_items(page)
        if not items:
            _click(nav, label)
            page.wait_for_timeout(1200)
            items = _menu_items(page)
        return items
    except (PlaywrightError, PlaywrightTimeoutError):
        return []


def back_to_overview(page) -> bool:
    """Never page.go_back(): the first run lost the session to it. Clicking
    OVERVIEW is a real in-app navigation, which the site allows."""
    if page.is_closed():
        return False
    try:
        home = page.get_by_text(re.compile(r"^overview$", re.I))
        if home.count() and _click(home, "OVERVIEW"):
            page.wait_for_timeout(2500)
            return True
    except (PlaywrightError, PlaywrightTimeoutError):
        pass
    return False


def wait_for_login(page, on_qr: Callable[[Path], None] | None = None,
                   on_expired: Callable[[], None] | None = None,
                   on_tick: Callable[[], None] | None = None) -> bool:
    """Blocks while you scan the QR. Returns False if the wait runs out.

    ICICI expires the code on its own timer and redraws the canvas, so the
    canvas is re-screenshotted every few seconds and republished whenever
    the code has actually changed (qr.publish does that comparison). `on_qr`
    is called with the path each time it does, which is how the widget's
    status file gets a new `updated` stamp and reloads the image — without
    it the popup would keep showing a code the bank has already retired.

    ICICI also stops drawing codes after a minute or two and leaves the
    tab empty, so an empty canvas twice over asks for a new code (see
    _QR_REVIVALS). When that stops working too, qr.png is removed and
    `on_expired` is called once: better an empty popup saying the code is
    gone than a code the phone will refuse.

    qr.png is removed the moment login succeeds; a caller that gives up
    has to call qr.forget() itself.
    """
    budget = (f"{config.LOGIN_TIMEOUT / 60:.0f} minutes" if config.LOGIN_TIMEOUT >= 90
              else f"{config.LOGIN_TIMEOUT:.0f} seconds")
    print(f"\nScan the QR with your iMobile app. Waiting up to {budget}…", flush=True)
    print("  (the code expires on its own timer — the page draws a fresh one, "
          "which is republished for the widget as it appears)", flush=True)
    deadline = time.monotonic() + config.LOGIN_TIMEOUT
    next_qr_check = time.monotonic() + _QR_POLL_S
    last_url = ""
    empty_polls = revivals = 0
    expired = False
    while time.monotonic() < deadline:
        if on_tick is not None:
            on_tick()   # popups: a nag over the login form hides the code
        # The canvas is only screenshotted while this is still the login
        # page. _QR_CANVAS matches any <canvas>, and the dashboard behind
        # the login has charts: a check that threw mid-navigation would
        # otherwise publish a slice of a chart as the login code.
        on_login_page = False
        try:
            url = page.url
            if url != last_url:
                print(f"  at {url[:110]}", flush=True)
                last_url = url
            body = page.locator("body").inner_text()
            if not _LOGGED_OUT_URL.search(url) or _LOGGED_IN_TEXT.search(body):
                print("  looks logged in.", flush=True)
                qr.forget()
                page.wait_for_timeout(2500)  # let the dashboard settle
                return True
            on_login_page = True
        except PlaywrightError:
            pass  # mid-navigation; try again
        if on_login_page and time.monotonic() >= next_qr_check:
            next_qr_check = time.monotonic() + _QR_POLL_S
            shot = capture_qr(page)
            # Two empty polls in a row, so a canvas caught between redraws
            # does not spend a revival.
            empty_polls = 0 if shot else empty_polls + 1
            if empty_polls >= 2 and revivals < _QR_REVIVALS:
                revivals += 1
                empty_polls = 0
                print(f"  the QR tab went empty; asking for a new code "
                      f"({revivals} of {_QR_REVIVALS}).", flush=True)
                shot = _ask_for_a_new_code(page)
                if not shot:
                    print("    no code came back.", flush=True)
            if not shot and revivals >= _QR_REVIVALS and not expired:
                expired = True
                qr.forget()
                print("  the code is gone and ICICI is not drawing another; "
                      "clearing it rather than showing a dead one.", flush=True)
                if on_expired is not None:
                    on_expired()
            fresh = qr.publish(shot)
            if fresh is not None:
                print("  the page drew a fresh code; republished it.", flush=True)
                if on_qr is not None:
                    on_qr(fresh)
        time.sleep(1.0)
    return False


# What the credit-card page prints, as confirmed across three live runs:
#   "Classic RuPay -7707 ₹ 0 Min amount due ₹0 … 6000 **** **** 7707 …
#    Total spent + ₹40 C.R. Total amount due ₹0
#    Available credit limit ₹1,50,040 … ₹1,50,000 TOTAL CARD LIMIT"
_CARD_FIELDS = (
    # The card's name and last four are read by _read_card(), not a pattern:
    # the name is whatever title-case words (and acronyms such as ICICI or
    # VISA) sit in front of "-8808", with the all-caps nav dropped.
    ("number", re.compile(r"(\d{4}(?:\s+\*{4}){2}\s+\d{4})")),
    ("holder", re.compile(r"([A-Z][A-Z ]{4,30})\s+\d{4}(?:\s+\*{4})")),
    # Wordings differ between cards and page versions, so each figure has a few
    # spellings and the rupee mark is optional ("Rs", "INR" or nothing at all).
    ("minimumDue", re.compile(r"Min(?:imum)?\.? (?:amount )?due\s*[:\-]?\s*(?:₹|Rs\.?|INR)?\s?([\d,]+(?:\.\d{2})?)", re.I)),
    ("totalDue", re.compile(r"(?<!Min )(?<!Min\. )(?<!Minimum )(?:Total (?:amount )?due|Total outstanding|Amount due|Outstanding (?:amount|balance))\s*[:\-]?\s*(?:₹|Rs\.?|INR)?\s?([\d,]+(?:\.\d{2})?)", re.I)),
    ("spentThisCycle", re.compile(r"Total spent\s*([+-])?\s*₹\s?([\d,]+(?:\.\d{2})?)\s*(C\.R\.|D\.R\.)?", re.I)),
    ("availableLimit", re.compile(r"Available (?:credit )?limit\s*[:\-]?\s*(?:₹|Rs\.?|INR)?\s?([\d,]+(?:\.\d{2})?)", re.I)),
    # The strict original first; the looser wordings only when it found nothing, and never
    # the "Available credit limit" figure.
    ("totalLimit", re.compile(r"₹\s?([\d,]+(?:\.\d{2})?)\s*TOTAL CARD LIMIT", re.I)),
    ("totalLimit", re.compile(r"(?:₹|Rs\.?|INR)?\s?([\d,]+(?:\.\d{2})?)\s*TOTAL (?:CARD |CREDIT )?LIMIT", re.I)),
    ("totalLimit", re.compile(r"(?<!Available )(?:Total |Card |Credit )limit\s*[:\-]?\s*(?:₹|Rs\.?|INR)?\s?([\d,]+(?:\.\d{2})?)", re.I)),
)
_NO_TRANSACTIONS = re.compile(r"no transactions in this billing cycle", re.I)
_DUE_IN = re.compile(r"DUE IN\s+\d+\s+days?\s+([A-Za-z]{3})[A-Za-z]*\.?\s+(\d{1,2}),?\s+(\d{4})", re.I)


# Capitals that belong to a card's name; any other all-caps word in front of
# it is the page's nav ("CUSTOMER SERVICE Classic RuPay -7707").
_NAME_ACRONYMS = {"ICICI", "VISA", "HDFC", "SBI", "AXIS", "UPI", "RUPAY", "MASTERCARD", "AMEX", "NFC"}
_CARD_LAST4 = re.compile(r"(?<![\d*])-\s?(\d{4})(?!\d)")


def _read_card(text: str) -> dict:
    """"Platinum ICICI Bank VISA -8808 ₹ 0", "Platinum ... -8808" (the chip
    cut by CSS) and "Classic RuPay -7707 ₹ 0" -> name and last four."""
    for m in _CARD_LAST4.finditer(text):
        before = re.sub(r"(?:\.{2,}|…)\s*$", "", text[:m.start()].rstrip()).split()
        words: list[str] = []
        for word in reversed(before[-8:]):
            if not word.isalpha() or (word.isupper() and word not in _NAME_ACRONYMS):
                break
            words.append(word)
        if words:
            return {"cardName": " ".join(reversed(words)), "last4": m.group(1)}
    return {}


def card_details(text: str) -> dict:
    """The card's figures, read out of the page's visible text. Only what
    is actually there — a field the page did not print is left out rather
    than guessed, so the gap is visible in the printout."""
    found: dict = _read_card(text)
    for name, pattern in _CARD_FIELDS:
        if name in found:
            continue                      # an earlier, stricter spelling already read it
        m = pattern.search(text)
        if not m:
            continue
        if name == "spentThisCycle":
            sign, amount, marker = m.group(1) or "", m.group(2), (m.group(3) or "").upper()
            # "+ ₹40 C.R." is money the bank owes back, not spend.
            found["spentThisCycle"] = f"{'-' if marker == 'C.R.' else sign}₹{amount}"
        else:
            value = next((g for g in m.groups() if g), None)
            if value is None:
                continue
            found[name] = value if name in ("number", "holder") else f"₹{value}"
    if "last4" not in found and found.get("number"):
        found["last4"] = found["number"][-4:]       # the masked number ends in the last four
    if _NO_TRANSACTIONS.search(text):
        found["transactionsThisCycle"] = "none"
    due = _DUE_IN.search(text)
    if due:                               # "DUE IN 17 days Nov 30, 2026" -> the wording bill_dates() reads
        found["dueText"] = f"Due on {int(due.group(2))} {due.group(1).title()} {due.group(3)}"
    return found


# No OTP step here, deliberately. Earlier runs kept hitting one, and it
# turned out the probe summoned it itself by clicking the card page's eye
# toggle, which unmasks the card number and expiry. Nothing this fetcher
# needs is behind an OTP, so there is nothing to type: if a future page
# does ask for one, add the step then, rather than carrying code for a
# prompt that only ever fired by mistake.


def settle(page, seconds: float = 8.0) -> None:
    """Angular fills these pages well after load; the third run captured
    /bank-account before its content arrived."""
    try:
        page.wait_for_load_state("networkidle", timeout=seconds * 1000)
    except (PlaywrightError, PlaywrightTimeoutError):
        pass
    page.wait_for_timeout(2500)


# --- the card page fills in in stages -------------------------------------------
# A fixed pause read the page while it still showed only the nav. These wait
# for the content itself.

_PAGE_READY_FIGURE = re.compile(r"Total amount due|Available credit limit", re.I)
_PAGE_READY_CARD = re.compile(r"-\s?\d{4}")
_DATE_LEAF = re.compile(r"^\d{1,2} [A-Z][a-z]{2}$")

_DATE_LEAVES_JS = r"""() => {
  const rendered = e => { const r = e.getBoundingClientRect();
    return r.width > 0 && r.height > 0 && getComputedStyle(e).visibility !== 'hidden'; };
  const DATE = /^\d{1,2} [A-Z][a-z]{2}$/;
  return [...document.querySelectorAll('body *')]
    .filter(e => e.children.length === 0 && DATE.test((e.textContent || '').trim()) && rendered(e))
    .map(e => e.textContent.trim());
}"""


def date_leaves(page) -> list[str]:
    try:
        return page.evaluate(_DATE_LEAVES_JS)
    except PlaywrightError:
        return []


def wait_for_card_page(page, timeout: float = 45.0, poll: float = 1.0) -> bool:
    """Until the page shows a figure label and a card number. Prints what
    happened; returns whether the content arrived."""
    start = time.monotonic()
    while True:
        text = _text(page)
        if _PAGE_READY_FIGURE.search(text) and _PAGE_READY_CARD.search(text):
            print(f"  card page content ready after {time.monotonic() - start:.0f} s", flush=True)
            return True
        if time.monotonic() - start >= timeout:
            print(f"  the card page was still empty after {timeout:.0f} s", flush=True)
            return False
        page.wait_for_timeout(int(poll * 1000))


def wait_for_transactions(page, timeout: float = 15.0, poll: float = 1.0) -> bool:
    """Until the first transaction row (a date leaf) or the page's own
    "no transactions" text is there."""
    start = time.monotonic()
    while True:
        if date_leaves(page) or _NO_TRANSACTIONS.search(_text(page)):
            return True
        if time.monotonic() - start >= timeout:
            print(f"  no transaction row appeared within {timeout:.0f} s", flush=True)
            return False
        page.wait_for_timeout(int(poll * 1000))


# --- transactions ---------------------------------------------------------------

_MONTHS = {m: i for i, m in enumerate(
    ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"], 1)}
_STATUS_WORDS = ("Unbilled", "Billed", "Received", "Pending")
_AMOUNT = re.compile(r"([+\-−–])?\s*₹\s*([\d,]+(?:\.\d+)?)")
_REWARDS = re.compile(r"Rewards\s*:?\s*([+\-]?\s*\d+)", re.I)
_CREDIT_NAME = re.compile(r"received|payment", re.I)


def _today() -> date:
    return date.today()


# Each transaction row, found by structure: a leaf holding "7 Nov", then the
# nearest ancestor with exactly one such leaf, a rupee amount and the
# status/rewards line (else the nearest with just the amount). Class names
# are not used. The amount's own computed colour carries the direction.
_ROWS_JS = r"""() => {
  const DATE = /^\d{1,2} [A-Z][a-z]{2}$/;
  const isDate = e => e.children.length === 0 && DATE.test((e.textContent || '').trim());
  const rendered = e => { const r = e.getBoundingClientRect();
    return r.width > 0 && r.height > 0 && getComputedStyle(e).visibility !== 'hidden'; };
  const leaves = [...document.querySelectorAll('body *')].filter(e => isDate(e) && rendered(e));
  const out = [];
  for (const d of leaves) {
    let el = d.parentElement, row = null, bare = null;
    while (el && el !== document.body) {
      const n = [...el.querySelectorAll('*')].filter(isDate).length;
      if (n > 1) break;
      const t = el.innerText || '';
      if (n === 1 && t.includes('₹')) {
        // the date and amount often share a small wrapper that lacks the name:
        // keep climbing until the status / rewards line is inside too
        if (/Rewards|Unbilled|Billed|Received|Pending/i.test(t)) { row = el; break; }
        bare = bare || el;
      }
      el = el.parentElement;
    }
    row = row || bare;
    if (!row) continue;
    const amounts = [...row.querySelectorAll('*')].filter(
      e => (e.textContent || '').includes('₹') && ![...e.children].some(c => (c.textContent || '').includes('₹')));
    const a = amounts[0];
    out.push({
      date: d.textContent.trim(),
      lines: (row.innerText || '').split('\n').map(s => s.trim()).filter(Boolean),
      color: a ? getComputedStyle(a).color : '',
    });
  }
  return out;
}"""


def _rgb(color: str):
    m = re.match(r"rgba?\(\s*(\d+)[ ,]+(\d+)[ ,]+(\d+)", color or "")
    return tuple(int(x) for x in m.groups()) if m else None


def _colour_direction(color: str) -> str | None:
    """red-ish (r > g) = debit, green-ish (g > r) = credit, grey = None."""
    rgb = _rgb(color)
    if not rgb or rgb[0] == rgb[1]:
        return None
    return "debit" if rgb[0] > rgb[1] else "credit"


def parse_row(raw: dict) -> dict | None:
    """One scraped row ({date, lines, color}) -> merchant, amount (positive),
    direction and the rest. None when it has no readable amount."""
    lines = raw.get("lines") or []
    amount_line = next((l for l in lines if "₹" in l), None)
    m = _AMOUNT.search(amount_line or "")
    if not m:
        return None
    sign, amount = m.group(1) or "", float(m.group(2).replace(",", ""))
    if not sign:                                      # a sign printed on a line of its own
        i = lines.index(amount_line)
        if i and lines[i - 1] in ("+", "-", "−", "–"):
            sign = lines[i - 1]
    status = next((w for l in lines for w in _STATUS_WORDS if re.search(rf"\b{w}\b", l, re.I)), "")
    status = status.capitalize()
    r = next((_REWARDS.search(l) for l in lines if "rewards" in l.lower()), None)
    rewards = int(re.sub(r"\s+", "", r.group(1))) if r else None
    name = next((l for l in lines if l != raw.get("date") and "₹" not in l and "rewards" not in l.lower()
                 and l not in ("+", "-", "−", "–") and not _DATE_LEAF.match(l)
                 and l.capitalize() not in _STATUS_WORDS), "")
    name = re.sub(r"\s*(?:-\s*)?(?:\.{3}|…)\s*$", "", name).strip()
    by_colour = _colour_direction(raw.get("color", ""))
    by_words = "credit" if (status == "Received" or _CREDIT_NAME.search(name) or sign == "+") else "debit"
    if by_colour is None:
        direction, certain = by_words, False
    elif by_colour == by_words:
        direction, certain = by_colour, True
    else:                                             # the signals disagree: the status word decides
        direction, certain = ("credit" if status == "Received" else "debit"), False
    return {"merchant": name, "date_text": raw["date"], "amount": amount, "direction": direction,
            "sign_certain": certain, "sign": sign, "status": status, "rewards": rewards, "color": raw.get("color", "")}


def assign_years(date_texts: list[str], today: date | None = None) -> list[date | None]:
    """"7 Nov" has no year. The list is newest first: start from this year
    (a date still ahead of today is last year's); when the month number goes
    up while walking down the list, the year drops by one."""
    today = today or _today()
    year, prev_month, out = today.year, None, []
    for text in date_texts:
        day_s, mon = text.split()
        month = _MONTHS.get(mon)
        if month is None:
            out.append(None)
            continue
        if prev_month is not None and month > prev_month:
            year -= 1
        try:
            d = date(year, month, int(day_s))
            if prev_month is None and d > today:
                year -= 1
                d = date(year, month, int(day_s))
        except ValueError:
            d = None
        prev_month = month
        out.append(d)
    return out


def _letters(name: str) -> str:
    return re.sub(r"[^a-z]", "", name.lower())


def _key(row: dict) -> tuple:
    """(day-month text, signed amount, first 8 letters of the name): the
    same row has the same key in a pass that shows a truncated name and in
    one that shows the full name."""
    signed = -row["amount"] if row["direction"] == "debit" else row["amount"]
    return (row["date_text"], round(signed, 2), _letters(row["merchant"])[:8])


def dedupe_passes(rows: list[dict]) -> list[dict]:
    """The page can hold the list several times over (the loader appends it
    again, or the button was pressed twice). Split the sequence into passes
    (a new pass starts where the first row's key, and the second's, come
    round again), then merge them as a multiset union: per key the largest
    count seen in any one pass, the longest name seen, and the order of the
    longest pass. Two genuine identical rows survive; a repeat adds nothing."""
    if not rows:
        return []
    keys = [_key(r) for r in rows]
    starts = [0]
    for i in range(1, len(rows)):
        if keys[i] != keys[0]:
            continue
        if len(rows) - i >= 2 and len(rows) >= 2 and keys[i + 1] != keys[1]:
            continue
        starts.append(i)
    passes = [rows[a:b] for a, b in zip(starts, starts[1:] + [len(rows)])]
    longest = max(passes, key=len)
    best_name: dict[tuple, str] = {}
    count: Counter = Counter()
    for p in passes:
        seen: Counter = Counter()
        for r in p:
            k = _key(r)
            seen[k] += 1
            if len(r["merchant"]) > len(best_name.get(k, "")):
                best_name[k] = r["merchant"]
        for k, n in seen.items():
            count[k] = max(count[k], n)
    out, used = [], Counter()
    for pool in (longest, *passes):          # leftovers from shorter passes go after the longest pass
        for r in pool:
            k = _key(r)
            if used[k] < count[k]:
                used[k] += 1
                out.append({**r, "merchant": best_name[k]})
    return out


def _scrape(page) -> list[dict]:
    try:
        scraped = page.evaluate(_ROWS_JS)
    except PlaywrightError:
        return []
    return [row for row in (parse_row(raw) for raw in scraped) if row is not None]


def unique_count(page) -> int:
    return len(dedupe_passes(_scrape(page)))


def read_transactions(page, today: date | None = None, max_age_days: int = 400) -> list[dict]:
    """The transaction rows on screen now, newest first, each with
    merchant, date (ISO), amount (positive), direction ('debit'/'credit'),
    sign_certain, status and rewards. Repeated passes of the list are
    merged first (see dedupe_passes); years are assigned afterwards."""
    raw_rows = _scrape(page)
    parsed = dedupe_passes(raw_rows)
    if len(parsed) != len(raw_rows):
        print(f"  the page held {len(raw_rows)} rows in the DOM; {len(parsed)} are unique", flush=True)
    dates = assign_years([r["date_text"] for r in parsed], today)
    today = today or _today()
    rows = []
    for row, d in zip(parsed, dates):
        if d is None:
            continue
        if (today - d).days > max_age_days:
            print(f"  note: {d.isoformat()} {row['merchant']} is {(today - d).days} days old "
                  f"(over {max_age_days}); kept because the page lists it, check the year", flush=True)
        rows.append({**row, "date": d.isoformat()})
    return rows


_MORE = re.compile(r"view more transactions", re.I)
_MORE_SELECTOR = "div.viewMoreTransaction button"


def _more_button(page):
    """The VIEW MORE button: the real selector first, the text as fallback.
    None when no rendered one is there."""
    for loc in (page.locator(_MORE_SELECTOR), page.get_by_text(_MORE)):
        try:
            shown = loc.locator("visible=true")
            if shown.count():
                return shown.first
        except PlaywrightError:
            continue
    return None


def load_all_transactions(page, max_clicks: int = 40, max_age_days: int = 400) -> tuple[list[dict], bool]:
    """Reads the list, pressing VIEW MORE TRANSACTIONS until the button goes,
    a press adds no UNIQUE row (the DOM count is not trusted: the page may
    repeat the list), `max_clicks` or the oldest row is more than
    `max_age_days` old. Returns (rows, complete): complete only when the
    button went, so the whole cycle was read."""
    complete = False
    for click in range(max_clicks + 1):
        button = _more_button(page)
        if button is None:
            complete = True
            break
        if click == max_clicks:
            print(f"  stopped after {max_clicks} presses of VIEW MORE", flush=True)
            break
        unique = read_transactions(page, max_age_days=10**6)
        if unique and (_today() - date.fromisoformat(unique[-1]["date"])).days > max_age_days:
            break
        before = len(unique)
        if not _click(button, "VIEW MORE TRANSACTIONS"):
            break
        for _ in range(8):
            page.wait_for_timeout(1000)
            if unique_count(page) > before:
                break
        else:
            print(f"  VIEW MORE added no unique rows (still {before}); stopping", flush=True)
            break
    return read_transactions(page, max_age_days=max_age_days), complete


# --- the PAST tab ---------------------------------------------------------------

def mask_keep4(text: str) -> str:
    """Digit runs of four or more keep only their last four digits; shorter
    runs are masked whole. Amounts, dates and account numbers do not leak."""
    def sub(m):
        d = m.group(0)
        return "•" * (len(d) - 4) + d[-4:] if len(d) >= 4 else "•" * len(d)
    return re.sub(r"\d+", sub, text)


_TAB_TEXT_JS = "() => { const e = document.querySelector('div.tabContent'); return e ? (e.innerText || '') : null; }"
_PAST_APPEARED_JS = """() => !!document.querySelector('div.past *, [class*=pastContent] *')"""
_OUTLINE_JS = r"""() => {
  const root = document.querySelector('div.tabContent');
  if (!root) return [];
  return [...root.querySelectorAll('*')].slice(0, 80).map(e => ({
    tag: e.tagName.toLowerCase(),
    cls: (typeof e.className === 'string' ? e.className : '').trim(),
    text: (e.innerText || e.textContent || '').replace(/\s+/g, ' ').trim().slice(0, 40),
  }));
}"""
_PAST_TAB_TEXT = re.compile(r"^\s*past\s*$", re.I)
_CURRENT_TAB_TEXT = re.compile(r"^\s*current\s*$", re.I)


def _tab(page, pattern):
    tab = page.locator("li.tabItem", has_text=pattern)
    try:
        if tab.count():
            return tab.first
        fallback = page.get_by_text(pattern)
        return fallback.first if fallback.count() else None
    except PlaywrightError:
        return None


def _tab_changed(page, before) -> bool:
    try:
        if page.evaluate(_TAB_TEXT_JS) != before:
            return True
        return bool(page.evaluate(_PAST_APPEARED_JS))
    except PlaywrightError:
        return False


def _wait_tab_change(page, before, seconds: float) -> bool:
    end = time.monotonic() + seconds
    while True:
        if _tab_changed(page, before):
            return True
        if time.monotonic() >= end:
            return False
        page.wait_for_timeout(500)


def _open_tab(page, pattern, what: str, waits=(7, 7, 6)) -> tuple[bool, str]:
    """Opens a statement tab. Three ways to press the SAME located element
    (forced click, its own el.click(), a dispatched MouseEvent), each given
    a few seconds to change the tab content. Returns (changed, reason)."""
    tab = _tab(page, pattern)
    if tab is None:
        return False, f"no {what} tab on the page"
    try:
        before = page.evaluate(_TAB_TEXT_JS)
    except PlaywrightError:
        before = None
    try:
        tab.scroll_into_view_if_needed(timeout=3000)
    except (PlaywrightError, PlaywrightTimeoutError):
        pass
    attempts = (
        ("click", lambda: tab.click(force=True, timeout=4000)),
        ("el.click()", lambda: tab.evaluate_handle("el => { el.click(); return true; }", timeout=4000)),
        ("dispatchEvent", lambda: tab.evaluate(
            "el => el.dispatchEvent(new MouseEvent('click', {bubbles: true}))", timeout=4000)),
    )
    for (name, act), wait in zip(attempts, waits):
        try:
            act()
        except (PlaywrightError, PlaywrightTimeoutError) as exc:
            print(f"    {what} tab: {name} refused ({str(exc).splitlines()[0][:60]})", flush=True)
            continue
        if _wait_tab_change(page, before, wait):
            print(f"    {what} tab opened by {name}", flush=True)
            return True, ""
        print(f"    {what} tab: {name} done, content did not change in {wait} s", flush=True)
    return False, f"the {what} tab content did not change after 3 click attempts"


_PERIOD = re.compile(
    r"\d{1,2}\s+[A-Z][a-z]{2,8}\s+\d{4}|[A-Z][a-z]{2,8}\s+\d{4}|\d{1,2}/\d{1,2}/\d{2,4}|"
    r"\d{1,2}\s+[A-Z][a-z]{2}\s*[-–to]+\s*\d{1,2}\s+[A-Z][a-z]{2}")
_PAST_LIST_JS = r"""() => {
  const root = document.querySelector('div.tabContent') || document.body;
  const rendered = e => { const r = e.getBoundingClientRect(); return r.width > 0 && r.height > 0; };
  const out = {text: [], download: []};
  for (const e of root.querySelectorAll('*')) {
    if (!rendered(e)) continue;
    const t = (e.innerText || '').replace(/\s+/g, ' ').trim();
    if (!t) continue;
    if (/download/i.test(t) && t.length <= 40 && e.children.length <= 2) out.download.push(t);
    else if (e.children.length === 0 && t.length <= 60) out.text.push(t);
  }
  return out;
}"""


def read_past_statements(page) -> dict:
    """Only LISTS what the PAST view shows (period labels, Download buttons)
    into the run log. Defensive: it never raises and writes nothing else."""
    found = {"periods": [], "downloads": []}
    try:
        seen = page.evaluate(_PAST_LIST_JS)
    except PlaywrightError:
        print("  past statements: the view could not be read", flush=True)
        return found
    for t in seen["text"]:
        if _PERIOD.search(t) and t not in found["periods"]:
            found["periods"].append(t)
    for t in seen["download"]:
        if t not in found["downloads"]:
            found["downloads"].append(t)
    print(f"  past statements seen: {len(found['periods'])} period label(s), "
          f"{len(found['downloads'])} download control(s)", flush=True)
    for t in found["periods"][:40]:
        print(f"    period: {mask_keep4(t)}", flush=True)
    for t in found["downloads"][:40]:
        print(f"    download: {mask_keep4(t)}", flush=True)
    return found


def dump_past_tab(page, dump, output_dir) -> tuple[str | None, str]:
    """Opens the PAST statements tab, saves it (private html + png), writes
    its visible text (digits masked) and an element outline to the run log,
    lists what read_past_statements can see, then goes back to CURRENT.
    Returns (saved path or None, reason when None). Never fails the run."""
    try:
        opened, reason = _open_tab(page, _PAST_TAB_TEXT, "PAST")
        if not opened:
            return None, reason
        saved = dump(page, output_dir, "card-page-past")
        try:
            text = page.evaluate(_TAB_TEXT_JS) or ""
            print("  PAST tab text: " + mask_keep4(re.sub(r"\s+", " ", text))[:3000], flush=True)
            outline = page.evaluate(_OUTLINE_JS)
            print(f"  PAST tab outline ({len(outline)} element(s)):", flush=True)
            for o in outline:
                print(f"    <{o['tag']} class=\"{o['cls'][:60]}\"> {mask_keep4(o['text'])}", flush=True)
            read_past_statements(page)
        except PlaywrightError as exc:
            print(f"  could not log the PAST tab text: {str(exc).splitlines()[0][:70]}", flush=True)
        _open_tab(page, _CURRENT_TAB_TEXT, "CURRENT", waits=(4, 3, 3))
        return saved, ""
    except (PlaywrightError, PlaywrightTimeoutError) as exc:
        return None, f"error: {str(exc).splitlines()[0][:70]}"


def capture_card_statements(page, summary: dict) -> None:
    """The statement tabs on the credit-card page, and a statement file if
    the site will give one up."""
    for pattern in _CARD_TABS:
        if page.is_closed():
            return
        tab = page.get_by_text(pattern)
        if tab.count() == 0:
            print(f"    no {pattern.pattern.strip('^$')} tab on this page", flush=True)
            continue
        name = f"card-tab-{pattern.pattern.strip('^$')}"
        print(f"    tab {pattern.pattern.strip('^$')}", flush=True)
        if _click(tab, name):
            settle(page, 6)
            reveal_amounts(page)
            summary["pages"][name] = {**_save(page, name), "headings": _headings(page)}

    for pattern in _DOWNLOADS:
        if page.is_closed():
            return
        button = page.get_by_text(pattern)
        if button.count() == 0:
            print(f"    no {pattern.pattern.strip('^$')} download button on this page", flush=True)
            continue
        label = pattern.pattern.strip("^$")
        try:
            with page.expect_download(timeout=20_000) as download:
                _click(button, label)
            saved = config.OUTPUT_DIR / f"statement.{label.lower()}"
            download.value.save_as(str(saved))
            summary.setdefault("downloads", []).append(saved.name)
            print(f"    downloaded {saved.name}", flush=True)
        except (PlaywrightError, PlaywrightTimeoutError):
            print(f"    no {label} download (it may need a date range first)", flush=True)


def run() -> int:
    config.ensure_output_dir()
    qr.forget()  # a code left by a killed run is not this run's
    summary: dict = {"loginUrl": config.LOGIN_URL, "pages": {}, "menus": {}}
    extra_pages: list = []

    with sync_playwright() as playwright:
        browser = browser_mod.launch(playwright)
        context, page = browser_mod.new_page(browser)
        # Keep tabs the site opens rather than closing them — a statement
        # may well open in one — but never let one replace the main page.
        context.on("page", lambda p: extra_pages.append(p))
        page.on("dialog", lambda d: d.dismiss())
        # Only a surprise close is worth reporting; the one in the cleanup
        # below is ours, and saying so there read like a failure after a
        # run that had in fact finished.
        closing_up = {"done": False}
        page.on("close", lambda: None if closing_up["done"]
                else print("  !! the site closed the main page", flush=True))
        page.set_default_timeout(30_000)

        try:
            print(f"Opening {config.LOGIN_URL}", flush=True)
            page.goto(config.LOGIN_URL, wait_until="domcontentloaded")
            page.wait_for_timeout(4000)  # Angular draws the form after load
            summary["qrShown"] = open_qr_tab(page)
            summary["pages"]["login"] = {**_save(page, "login"), "headings": _headings(page)}

            if not wait_for_login(page):
                print("\nNo login detected before the timeout. Nothing was scraped.", file=sys.stderr)
                _save(page, "login-timeout")
                return 1

            summary["landingUrl"] = page.url
            print(f"\nRevealing masked figures… {reveal_amounts(page)} toggles clicked", flush=True)
            print("Saving the overview…", flush=True)
            summary["pages"]["landing"] = {
                **_save(page, "landing"), "headings": _headings(page), "links": _links(page)}

            # Quick links first: "View Statement" is the shortest path to a
            # transaction list.
            for pattern in _QUICK_LINKS:
                if page.is_closed():
                    break
                link = page.get_by_text(pattern)
                if link.count() == 0:
                    continue
                label = " ".join(link.first.inner_text().split())
                name = f"quick-{_slug(label)}"
                print(f"  opening {label!r}", flush=True)
                if _click(link, label):
                    page.wait_for_timeout(4500)
                    if page.is_closed():
                        print("    the site closed the page on that click.", flush=True)
                        break
                    reveal_amounts(page)
                    summary["pages"][name] = {**_save(page, name), "headings": _headings(page),
                                              "links": _links(page)}
                    print(f"    now at {page.url[:80]}", flush=True)
                back_to_overview(page)

            # Then the card, through the sidenav — the only navigation
            # this site tolerates.
            for label, wanted in _ROUTES:
                if page.is_closed():
                    print("  stopping: the session is gone.", flush=True)
                    break
                items = open_menu(page, label)
                summary["menus"][label] = items
                print(f"  {label}: {', '.join(items[:6]) or '(no items found)'}", flush=True)
                target = next((i for i in items if wanted.search(i)), None)
                if not target:
                    continue
                name = f"menu-{_slug(label)}-{_slug(target)}"
                print(f"    opening {target!r}", flush=True)
                # The open submenu's markup is worth keeping whether or not
                # the click lands: it is where the real selectors live.
                _save(page, f"{name}-menu-open")
                if not _click(page.get_by_text(re.compile(rf"^{re.escape(target)}$", re.I)), target):
                    continue
                settle(page)
                if page.is_closed():
                    print("    the site closed the page on that click.", flush=True)
                    break
                reveal_amounts(page)
                summary["pages"][name] = {**_save(page, name), "headings": _headings(page),
                                          "links": _links(page)}
                print(f"    now at {page.url[:80]}", flush=True)
                if "credit-card" in page.url:
                    captured = _text(page) or (config.OUTPUT_DIR / f"{name}.txt").read_text(
                        encoding="utf-8", errors="replace")
                    summary["card"] = card_details(captured)
                    capture_card_statements(page, summary)

            # Anything the site opened in a tab of its own.
            for i, other in enumerate(p for p in extra_pages if not p.is_closed()):
                print(f"  saving extra tab {other.url[:70]}", flush=True)
                reveal_amounts(other)
                summary["pages"][f"tab-{i + 1}"] = {**_save(other, f"tab-{i + 1}"),
                                                    "headings": _headings(other)}
        finally:
            qr.forget()
            (config.OUTPUT_DIR / "probe-summary.json").write_text(
                json.dumps(summary, indent=2, ensure_ascii=False), encoding="utf-8")
            # Printed here, not at the end of run(): the site closing the
            # page mid-walk must not cost you the figures already read.
            if summary.get("pages"):
                print(f"\nSaved {len(summary['pages'])} pages to {config.OUTPUT_DIR}")
                print_findings(summary)
            if os.environ.get("ICICI_KEEP_OPEN") == "1" and not page.is_closed():
                read_line("\n  Done. Press Enter to close the browser: ", hidden=False, timeout=600)
            print("  closing the browser.", flush=True)
            closing_up["done"] = True
            for target in (*extra_pages, page):
                try:
                    if not target.is_closed():
                        target.close()
                except PlaywrightError:
                    pass
            try:
                context.close()
                browser.close()
            except PlaywrightError:
                pass

    return 0


def print_findings(summary: dict) -> None:
    """The point of the run, in the terminal: what the card says, where the
    files are, and what is still missing."""
    card = summary.get("card") or {}
    print("\n" + "─" * 58)
    if card:
        title = f"{card.get('cardName', 'Credit card')} ••{card.get('last4', '????')}"
        print(f"  {title}")
        if card.get("holder"):
            print(f"  {card['holder'].title()}   {card.get('number', '')}")
        print()
        for label, key in (("Total amount due", "totalDue"),
                           ("Minimum due", "minimumDue"),
                           ("Spent this cycle", "spentThisCycle"),
                           ("Available limit", "availableLimit"),
                           ("Total card limit", "totalLimit"),
                           ("Transactions this cycle", "transactionsThisCycle")):
            if key in card:
                print(f"  {label:<24} {card[key]}")
    else:
        print("  No card figures were read — the run did not reach the card page,")
        print("  or the page's wording has changed. The captures below say which.")

    if summary.get("downloads"):
        print(f"\n  Statements downloaded: {', '.join(summary['downloads'])}")

    print("\n  Captured pages:")
    for name, page in summary.get("pages", {}).items():
        url = (page.get("url") or "").replace("https://retailnetbanking.icici.bank.in", "")
        print(f"    {name:<34} {url[:46]}")
    print(f"\n  Files in {config.OUTPUT_DIR}")
    print("  probe-summary.json has the lot; the .txt files read fastest.")
    print("─" * 58)


if __name__ == "__main__":
    sys.exit(run())
