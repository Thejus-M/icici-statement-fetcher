"""Paths and settings for the ICICI fetcher.

Login: with ICICI_USER_ID and ICICI_PASSWORD in .env, the fetch logs in with them (the User ID tab,
nothing to do on the phone). Without them, or when ICICI asks for a CAPTCHA or an OTP, it falls back to
the QR, scanned with the iMobile app. The two values are credentials: never printed or logged; keep .env
private (chmod 600). ICICI_ACCOUNT_LAST4 only matters once more than one account turns up.
"""
from __future__ import annotations

import os
from pathlib import Path

from dotenv import load_dotenv

PROJECT_ROOT = Path(__file__).resolve().parent.parent
load_dotenv(PROJECT_ROOT / ".env")

LOGIN_URL = os.environ.get(
    "ICICI_LOGIN_URL",
    "https://retailnetbanking.icici.bank.in/login-page"
    "?utm_source=website&utm_medium=onelink&utm_campaign=home_home_na",
)

OUTPUT_DIR = PROJECT_ROOT / "output"

# Headless by default, like the other banks: the QR is screenshotted off
# the page and shown in the widget. ICICI_HEADED=1 shows the window (debug).
HEADED = os.environ.get("ICICI_HEADED", "0") == "1"

# How long the run waits for the scan before giving up, in seconds. Long
# enough for "Fetch all", where ICICI's QR waits behind HDFC's and Axis's
# prompts; the page redraws expired codes on its own (probe.wait_for_login).
LOGIN_TIMEOUT = float(os.environ.get("ICICI_LOGIN_TIMEOUT", "600"))

ICICI_ACCOUNT_LAST4 = os.environ.get("ICICI_ACCOUNT_LAST4", "").strip()

ICICI_USER_ID = os.environ.get("ICICI_USER_ID", "").strip()
ICICI_PASSWORD = os.environ.get("ICICI_PASSWORD", "")


def env_readable_by_others() -> bool:
    """True when .env holds the password and other users can read it."""
    try:
        return (PROJECT_ROOT / ".env").stat().st_mode & 0o077 != 0
    except OSError:
        return False


def ensure_output_dir() -> None:
    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
