"""Paths and settings for the ICICI fetcher.

Login is QR based — you scan the code on screen with the iMobile app — so
nothing here is a credential. ICICI_ACCOUNT_LAST4 only matters once more
than one account turns up.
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


def ensure_output_dir() -> None:
    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
