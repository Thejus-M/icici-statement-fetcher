"""ICICI card e-statements: every past statement period, as CSV.

DOWNLOAD PREVIOUS STATEMENT (card page, PAST tab) leaves the Angular app for
the older Finacle e-Statements page (form CustomViewEStatementsFG). Its
selects are hidden behind a custom dropdown widget, but they are real
<select>s and the page's own handlers listen to their change events:

  CustomViewEStatementsFG.CARD_NUMBER  change -> AJAX fills PERIOD
  CustomViewEStatementsFG.PERIOD       one option per statement
  img#CSV_Download                     generateEStatementCSVDownload()

Each file lands in output/statements/<last4>-<period>.csv; a period already
on disk is not downloaded again (a closed statement never changes).
"""
from __future__ import annotations

import re
from pathlib import Path

CARD = "select[name='CustomViewEStatementsFG.CARD_NUMBER']"
PERIOD = "select[name='CustomViewEStatementsFG.PERIOD']"


def _log(msg: str) -> None:
    print(f"  statements: {msg}", flush=True)


def _slug(text: str) -> str:
    return re.sub(r"[^0-9A-Za-z]+", "-", text).strip("-")[:40] or "period"


# This page overrides JS builtins, which breaks Playwright locators
# ("this._engines.keys is not a function"). Only page.evaluate is used here.
_OPTIONS_JS = """sel => { const s = document.querySelector(sel); if (!s) return [];
  const out = []; for (let i = 0; i < s.options.length; i++)
    out.push([s.options[i].value, (s.options[i].textContent || '').trim()]); return out; }"""
_SET_JS = """([sel, value]) => { const s = document.querySelector(sel); if (!s) return false;
  s.value = value;
  if (window.jQuery) { window.jQuery(s).trigger('change'); }
  else { s.dispatchEvent(new Event('change', {bubbles: true})); }
  return s.value === value; }"""


def _options(page, sel: str) -> list[tuple[str, str]]:
    return [(v, t) for v, t in page.evaluate(_OPTIONS_JS, sel) if v]


def _set(page, sel: str, value: str) -> bool:
    return bool(page.evaluate(_SET_JS, [sel, value]))


def select_card(page, last4: str) -> bool:
    for value, text in _options(page, CARD):
        if text.replace(" ", "").find(last4) >= 0 or value.endswith(last4):
            _set(page, CARD, value)
            for _ in range(20):
                if _options(page, PERIOD):
                    return True
                page.wait_for_timeout(500)
            _log(f"card ••{last4}: no statement periods appeared")
            return False
    _log(f"card ••{last4}: not in the e-statement card list")
    return False


def list_periods(page) -> list[tuple[str, str]]:
    return _options(page, PERIOD)


def download_all(page, last4: str, out_dir: Path, wanted: int | None = None) -> list[Path]:
    """Downloads every period's CSV that is not on disk yet. Returns all CSVs
    for the card (old and new). Never raises past one bad period."""
    out_dir.mkdir(parents=True, exist_ok=True)
    if not select_card(page, last4):
        return sorted(out_dir.glob(f"{last4}-*.csv"))
    periods = list_periods(page)
    _log(f"card ••{last4}: {len(periods)} period(s): {[t for _, t in periods]}")
    for value, text in periods[:wanted] if wanted else periods:
        dest = out_dir / f"{last4}-{_slug(text)}.csv"
        if dest.exists() and dest.stat().st_size:
            continue
        try:
            _set(page, PERIOD, value)
            page.wait_for_timeout(1500)
            with page.expect_download(timeout=30000) as info:
                page.evaluate("() => generateEStatementCSVDownload()")
            info.value.save_as(dest)
            _log(f"card ••{last4}: saved {dest.name}")
        except Exception as exc:  # noqa: BLE001 - next period still runs
            _log(f"card ••{last4}: period {text!r} failed: {str(exc).splitlines()[0][:120]}")
            page.wait_for_timeout(2000)
    return sorted(out_dir.glob(f"{last4}-*.csv"))


# --- reading and saving -----------------------------------------------------------

HEADER = ["Date", "Sr.No.", "Transaction Details"]


def parse_csv(path: Path) -> list[dict]:
    """One statement CSV -> rows in the database's shape. The file has a few
    lines of customer details, then a header row, a masked card number row,
    then one line per transaction. Amounts are rupees; "CR" in the last
    column is money in, anything else is money out. Sr.No. is ICICI's own
    reference, so the id is stable across runs and across overlapping files."""
    import csv
    import hashlib
    from datetime import datetime

    last4 = path.name.split("-", 1)[0]
    rows, in_table = [], False
    with path.open(newline="", encoding="utf-8-sig", errors="replace") as fh:
        for rec in csv.reader(fh):
            rec = [c.strip() for c in rec]
            if rec[:3] == HEADER:
                in_table = True
                continue
            if not in_table or len(rec) < 7 or not re.fullmatch(r"\d{2}/\d{2}/\d{4}", rec[0]):
                continue
            date = datetime.strptime(rec[0], "%d/%m/%Y").date().isoformat()
            amount = float(rec[5].replace(",", ""))
            if rec[6].upper() != "CR":
                amount = -amount
            ref = rec[1]
            digest = hashlib.sha256(f"ICICI|{last4}|{ref}|{date}|{amount:.2f}".encode()).hexdigest()[:16]
            rows.append({
                "id": f"icici-stmt-{digest}",
                "date": date,
                "merchant": re.sub(r"\s+", " ", rec[2]),
                "amount": amount,
                "currency": "INR",
                "status": "settled",
                "rawStatementRowId": f"icici-stmt-{digest}",
            })
    return rows


def read_all(last4: str, out_dir: Path) -> list[dict]:
    """Every statement on disk for the card, one row per Sr.No. (newest file wins)."""
    by_id: dict[str, dict] = {}
    for path in sorted(out_dir.glob(f"{last4}-*.csv")):
        for row in parse_csv(path):
            by_id[row["id"]] = row
    rows = sorted(by_id.values(), key=lambda r: r["date"])
    for i, row in enumerate(rows):
        row["seq"] = len(rows) - i
    return rows


def save_all(account_id: str, last4: str, out_dir: Path) -> tuple[int, int]:
    """Upserts every statement row on disk. Returns (rows read, rows new)."""
    from . import store
    rows = read_all(last4, out_dir)
    if not rows:
        return 0, 0
    return len(rows), store.ingest.upsert_rows(store.conn(), account_id, rows)
