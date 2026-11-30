"""Logging in with the user ID and password from .env (ICICI_USER_ID, ICICI_PASSWORD), the login
page's "User ID" tab, so nothing has to be done on the phone.

ICICI can put a CAPTCHA on the form or ask for an OTP (a new device). Those are ICICI's own checks: this
module never tries to answer them. It reports them, and the run falls back to the QR login. A refused
password is reported and never tried again in the same run (repeated tries can lock the account).
The user ID and password are never printed, logged or written anywhere.
"""
from __future__ import annotations

import re
import time

from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import TimeoutError as PlaywrightTimeoutError

USER_ID_TAB = "button.tab-btn[data-tts='User ID']"
# a CAPTCHA or an OTP field, by what the field itself is called (the page's notice text mentions
# "CAPTCHA" too, so the text alone is not a sign)
CAPTCHA_FIELD = ("img[src*='captcha' i], img[alt*='captcha' i], img[id*='captcha' i], "
                 "input[id*='captcha' i], input[name*='captcha' i], input[placeholder*='captcha' i], "
                 "canvas[id*='captcha' i]")
OTP_FIELD = ("input[id*='otp' i], input[name*='otp' i], input[placeholder*='otp' i], "
             "input[autocomplete='one-time-code']")
REFUSED_TEXT = re.compile(
    r"invalid (?:user ?id|password|credentials|login)|incorrect (?:user ?id|password)|"
    r"(?:user ?id|password) (?:is|you entered is) (?:invalid|incorrect|wrong)|account (?:is )?(?:locked|blocked)",
    re.I)

# What each outcome means for the person, for the widget's status line.
MESSAGES = {
    "captcha": "ICICI asked for a CAPTCHA, so the password login stopped. Scan the QR instead.",
    "otp": "ICICI asked for an OTP, so the password login stopped. Scan the QR instead.",
    "refused": "ICICI refused the user ID or password (check ICICI_USER_ID and ICICI_PASSWORD in .env). "
               "Scan the QR instead.",
    "no-form": "The ICICI User ID form was not found. Scan the QR instead.",
    "timeout": "The ICICI password login did not finish. Scan the QR instead.",
}


def _visible(page, selector: str) -> bool:
    loc = page.locator(selector)
    try:
        return any(loc.nth(i).is_visible() for i in range(min(loc.count(), 10)))
    except PlaywrightError:
        return False


def _fields(page):
    """(user ID input, password input) on the User ID tab, or (None, None)."""
    password = page.locator("input[type='password']")
    user = page.locator("input[type='text'], input[type='tel'], input:not([type])")
    pw = next((password.nth(i) for i in range(password.count()) if password.nth(i).is_visible()), None)
    uid = next((user.nth(i) for i in range(user.count())
                if user.nth(i).is_visible() and (user.nth(i).get_attribute("role") or "") != "combobox"), None)
    return uid, pw


def check_after_submit(page, is_logged_in) -> str | None:
    """One look at the page after Login was pressed: "in", "otp", "captcha", "refused", or None (still
    waiting). `is_logged_in(page)` is the same test the QR wait uses."""
    try:
        if is_logged_in(page):
            return "in"
        if _visible(page, OTP_FIELD):
            return "otp"
        if _visible(page, CAPTCHA_FIELD):
            return "captcha"
        if REFUSED_TEXT.search(page.locator("body").inner_text()):
            return "refused"
    except PlaywrightError:
        return None          # mid-navigation
    return None


def password_login(page, user_id: str, password: str, is_logged_in, save_page=None, timeout_s: float = 45) -> str:
    """Logs in on the User ID tab. Returns "in", "captcha", "otp", "refused", "no-form" or "timeout".
    `save_page(step)` keeps a copy of the page (its fields, never the values typed)."""
    tab = page.locator(USER_ID_TAB)
    try:
        if tab.count():
            tab.first.click(timeout=10_000)
            page.wait_for_timeout(1200)
    except (PlaywrightError, PlaywrightTimeoutError):
        pass
    if save_page is not None:
        save_page("login-userid")        # saved before anything is typed
    if _visible(page, CAPTCHA_FIELD):
        return "captcha"
    uid, pw = _fields(page)
    if uid is None or pw is None:
        return "no-form"
    try:
        uid.fill(user_id)
        pw.fill(password)
        button = page.get_by_role("button", name=re.compile(r"^\s*(log ?in|sign ?in|proceed|continue)\s*$", re.I))
        if button.count():
            button.first.click(timeout=10_000)
        else:
            pw.press("Enter")
    except (PlaywrightError, PlaywrightTimeoutError):
        return "no-form"
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        state = check_after_submit(page, is_logged_in)
        if state is not None:
            return state
        time.sleep(1.0)
    return "timeout"
