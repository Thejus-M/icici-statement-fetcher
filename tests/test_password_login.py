"""The user ID / password login: logs in, or stops and says why (CAPTCHA, OTP, refused) so the run can fall
back to the QR. Never answers a CAPTCHA or an OTP, never shows the values typed."""
import pytest
from playwright.sync_api import sync_playwright

from src.password_login import MESSAGES, password_login

FORM = """<html><body>
<button class="tab-btn" data-tts="User ID">User ID</button><button class="tab-btn" data-tts="QR code">QR Code</button>
<input role="combobox" type="text" aria-autocomplete="list">
<input type="text" id="uid"><input type="password" id="pw">{extra}
<button type="button" onclick="{onclick}">Login</button>
<div id="out"></div></body></html>"""


def logged_in(page):
    return "Logout" in page.locator("body").inner_text()


@pytest.fixture(scope="module")
def browser():
    with sync_playwright() as p:
        b = p.chromium.launch(headless=True)
        yield b
        b.close()


def run(browser, onclick, extra=""):
    page = browser.new_page()
    page.set_content(FORM.format(onclick=onclick, extra=extra))
    state = password_login(page, "user1", "secret-pass", logged_in, timeout_s=3)
    typed = page.eval_on_selector("#uid", "e => e.value")
    page.close()
    return state, typed


def test_logs_in(browser):
    state, typed = run(browser, "document.getElementById('out').innerText='Logout'")
    assert (state, typed) == ("in", "user1")


def test_a_captcha_on_the_form_stops_before_typing(browser):
    state, typed = run(browser, "", extra='<img id="captchaImg" src="data:,">')
    assert (state, typed) == ("captcha", "")


def test_an_otp_step_stops(browser):
    state, _ = run(browser, "document.getElementById('out').innerHTML='<input id=otpInput>'")
    assert state == "otp"


def test_a_refused_password_stops(browser):
    state, _ = run(browser, "document.getElementById('out').innerText='Invalid User ID or Password'")
    assert state == "refused"


def test_no_form(browser):
    page = browser.new_page()
    page.set_content("<html><body>nothing</body></html>")
    assert password_login(page, "u", "p", logged_in, timeout_s=1) == "no-form"
    page.close()


def test_the_notice_about_captcha_is_not_a_captcha(browser):
    # the real login page's notice says a CAPTCHA was introduced: the text alone must not stop the login
    state, _ = run(browser, "document.getElementById('out').innerText='Logout'",
                   extra="<p>An additional feature of CAPTCHA has been introduced</p>")
    assert state == "in"


def test_messages_never_hold_the_values():
    assert all("secret-pass" not in m and "user1" not in m for m in MESSAGES.values())
