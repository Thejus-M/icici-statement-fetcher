"""ICICI popups: which overlays count as popups and which must stop the run.

ICICI's modals are ng-bootstrap: <ngb-modal-window class="d-block modal fade
show"> over an <ngb-modal-backdrop>. The one seen on live runs is the card
page's "View Card Details" CVV/OTP modal (.confirmBlockModal.cvv-verification),
which a stray click on the masked card number opens and which sends an OTP
SMS. It is never filled in: its round close button (.mobile-close-modal) is
clicked and the run goes on. Generic handling lives in guard.handle_popups,
which saves the page to output/debug/ when a popup cannot be closed, so a new
one is a look at a file, not a guess."""
from __future__ import annotations

import re
from contextlib import suppress

from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import Page

from .guard import FetchError, StopRule, handle_popups

DIALOGS = "ngb-modal-window, .modal.show, .d-block.modal, [role=dialog][aria-modal=true]"

# Close buttons ICICI uses that guard's generic list does not know.
CLOSE_BUTTONS = ("ngb-modal-window .mobile-close-modal, ngb-modal-window button:has(svg.closing-btn), "
                 ".modal.show .mobile-close-modal")

STOP_RULES = [
    StopRule(r"(account|user|login|user id)\b.{0,40}\b(locked|blocked|suspended|frozen)|temporarily restricted",
             "ICICI says the login is locked or restricted. Sort it out with ICICI, then fetch again."),
    StopRule(r"another (active )?(login|session)|already logged in",
             "Another ICICI session is active. Log out of ICICI in a normal browser or wait 10 minutes, then fetch again."),
    StopRule(r"temporarily unavailable|under maintenance|scheduled (maintenance|downtime)",
             "ICICI net banking is under maintenance. Try again later.", exc=FetchError),
    StopRule(r"session (has )?(expired|timed out)|you (are|have been) logged out",
             "ICICI ended the session. Fetch again.", exc=FetchError),
]
KEEPALIVE = r"^(continue|stay logged in|extend( session)?|keep me logged in)$"


def _close_known(page: Page) -> list[str]:
    """ICICI's own close buttons first: the generic handler would try
    Escape and corner clicks before it found them."""
    notes = []
    with suppress(PlaywrightError):
        buttons = page.locator(CLOSE_BUTTONS)
        for i in range(min(buttons.count(), 5)):
            b = buttons.nth(i)
            if not b.is_visible():
                continue
            title = ""
            with suppress(PlaywrightError):
                title = " ".join(b.locator("xpath=ancestor::*[contains(@class,'modal-content')][1]")
                                 .inner_text(timeout=1000).split())[:40]
            with suppress(PlaywrightError):
                b.click(timeout=3000)
            with suppress(PlaywrightError):
                page.wait_for_timeout(600)
            note = re.sub(r"\d{4,}", "####", title) or "modal"
            print(f"popup handled (close button): {note}", flush=True)
            notes.append(note)
    return notes


def dismiss(page: Page) -> list[str]:
    """Close nags and stop for blocking popups (see STOP_RULES). Never raises
    for a page caught mid-navigation."""
    try:
        return _close_known(page) + handle_popups(page, DIALOGS, STOP_RULES, keepalive_re=KEEPALIVE)
    except PlaywrightError:
        return []
