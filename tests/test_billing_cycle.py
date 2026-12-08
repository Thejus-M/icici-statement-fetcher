"""Each ICICI card's own statement day: "5th" was written for every card (Classic ..2004 closes on the 4th)."""
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from src import store_card


def test_statement_day_per_card():
    folder = Path(tempfile.mkdtemp())
    for name in ("7707-5-9-2026-4-10-2026.csv", "7707-5-12-2025-4-1-2026.csv"):
        (folder / name).write_text("", encoding="utf-8")
    assert store_card.billing_cycle("Classic RuPay", "7707", folder) == "4th of every month"
    assert store_card.billing_cycle("Platinum ICICI Bank VISA", "8808", folder) == "5th of every month"
    assert store_card.billing_cycle("Classic RuPay", "9999", folder) == ""
