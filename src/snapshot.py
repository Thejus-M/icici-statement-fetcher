"""Snapshot: page dumps for readers not written yet.

Runs at the end of a normal run, once the card's data is saved. It only
looks: it opens pages through the side menu, saves them with guard.dump
(private html + png in output/debug) and logs what it found, last four
digits only. Every step is wrapped; a failure is logged and the next step
runs. It never raises and never touches the run's data.

Never clicked: the card page's eye toggle (.eyeIcon / .eyeArea), which
unmasks the card number and asks for an OTP.

Selectors seen in saved card-page HTML (certain):
  #cardPillContainer .pill            one pill per credit card
  p.card-name[title="<name>-<last4>"] the pill's name and last four
  li.tabItem (CURRENT / PAST)         via probe._open_tab
Side menu items "Accounts" and "Deposits" exist; their sub-items are not
in any saved page, so those are found by text (guessed).
"""
from __future__ import annotations

import re
import time

from .probe import (_CURRENT_TAB_TEXT, _PAST_TAB_TEXT, _click, _open_tab, mask_keep4, open_menu,
                    popups, wait_for_card_page)

PILLS = "#cardPillContainer .pill"
CARD_ITEM = re.compile(r"credit card", re.I)
ACCOUNT_ITEM = re.compile(r"saving|account summary|my accounts|accounts? overview|bank account", re.I)
DEPOSIT_ITEM = re.compile(r"fixed deposit|\bFDs?\b|deposit summary|my deposits|view deposits", re.I)
DETAIL_TEXT = re.compile(r"^\s*(view\s+)?details?\s*$", re.I)
EYE = re.compile(r"eye", re.I)
KEEP = 80          # dump() keeps the newest KEEP*2 files; the snapshot adds many


def _short(exc: Exception) -> str:
    return (str(exc).splitlines() or [type(exc).__name__])[0][:80]


def _log(msg: str) -> None:
    print(f"  snapshot: {mask_keep4(msg)}", flush=True)


class _Snap:
    def __init__(self, page, dump, output_dir, budget_s: float):
        self.page, self._dump, self.output_dir = page, dump, output_dir
        self.end = time.monotonic() + budget_s
        self.saved = 0
        self.errors = 0

    def time_left(self) -> bool:
        return time.monotonic() < self.end and not self.page.is_closed()

    def dump(self, step: str) -> None:
        try:
            path = self._dump(self.page, self.output_dir, f"snap-{step}", keep=KEEP)
            self.saved += 1
            _log(f"saved {step} (output/{path})")
        except Exception as exc:  # noqa: BLE001 - the snapshot never fails the run
            self.errors += 1
            _log(f"could not save {step}: {_short(exc)}")

    def step(self, what: str, fn, *args):
        """Run one step; log and count a failure, never raise."""
        if not self.time_left():
            _log(f"skipped {what}: time budget used")
            return None
        try:
            return fn(*args)
        except Exception as exc:  # noqa: BLE001
            self.errors += 1
            _log(f"{what} failed: {_short(exc)}")
            return None

    def open_menu_item(self, menu: str, pattern) -> str | None:
        """Open a side-menu item whose text matches pattern; returns its text."""
        items = open_menu(self.page, menu)
        _log(f"{menu} menu items: {items}")
        target = next((i for i in items if pattern.search(i)), None)
        if not target:
            return None
        loc = self.page.get_by_text(re.compile(rf"^\s*{re.escape(target)}\s*$", re.I))
        if not loc.count() or not _click(loc, target):
            return None
        self.page.wait_for_timeout(5000)
        popups.dismiss(self.page)
        return target


# --- 1. credit cards ------------------------------------------------------------

def _pill_last4(page) -> list[str]:
    out = []
    for i, title in enumerate(page.locator(f"{PILLS} p.card-name").evaluate_all(
            "els => els.map(e => e.getAttribute('title') || e.innerText || '')")):
        m = re.search(r"(\d{4})\s*$", title)
        out.append(m.group(1) if m else f"card{i + 1}")
    return out


def _previous_statement_probe(s: "_Snap", last4: str) -> None:
    """Opens DOWNLOAD PREVIOUS STATEMENT (XLS chosen) and saves what it shows:
    the period choices for the XLS reader. Downloads nothing. Never raises."""
    page = s.page
    try:
        xls = page.get_by_text(re.compile(r"^\s*XLS\s*$"))
        if xls.count():
            _click(xls.first, "XLS")
            page.wait_for_timeout(800)
        link = page.get_by_text(re.compile(r"download previous statement", re.I))
        if not link.count():
            _log(f"card ••{last4}: no DOWNLOAD PREVIOUS STATEMENT link")
            return
        # The click may start a file download straight away, which tears down the
        # page context; catch that download and keep the file for the XLS reader.
        try:
            with page.expect_download(timeout=10000) as dl_info:
                _click(link.first, "DOWNLOAD PREVIOUS STATEMENT")
            dl = dl_info.value
            out = s.output_dir / "statements"
            out.mkdir(parents=True, exist_ok=True)
            dest = out / f"{last4}-{time.strftime('%Y%m%d-%H%M%S')}-{dl.suggested_filename}"
            dl.save_as(dest)
            _log(f"card ••{last4} previous statement downloaded: output/statements/{dest.name}")
            page.wait_for_load_state("domcontentloaded")
            page.wait_for_timeout(2000)
        except Exception as exc:  # noqa: BLE001 - no download: a dialog opened instead
            _log(f"card ••{last4} no direct download ({_short(exc)}); reading the dialog")
            page.wait_for_load_state("domcontentloaded")
            # The click opens a new route that renders slowly; wait for real text.
            for n in range(30):
                try:
                    text = page.evaluate("() => document.body ? document.body.innerText : ''") or ""
                except Exception:  # noqa: BLE001 - still navigating
                    text = ""
                if n % 5 == 0:
                    _log(f"card ••{last4} wait {n}s url={page.url} text={len(text.strip())}")
                if len(text.strip()) > 200:
                    break
                page.wait_for_timeout(1000)
            _log(f"card ••{last4} after click: url={page.url} tabs={len(page.context.pages)}")
            for i, other in enumerate(page.context.pages):
                if other is not page:
                    _log(f"card ••{last4} other tab {i}: {other.url}")
                    try:
                        other.wait_for_load_state("domcontentloaded")
                        other.wait_for_timeout(5000)
                        s._dump(other, s.output_dir, f"snap-card-{last4}-prevstmt-tab{i}", keep=KEEP)
                    except Exception as exc2:  # noqa: BLE001
                        _log(f"tab {i} dump failed: {_short(exc2)}")
        popups_text = page.evaluate("""() => [...document.querySelectorAll('mat-dialog-container, [role=dialog], .modal, .cdk-overlay-pane')]
            .map(e => e.innerText).join(' || ')""")
        _log(f"card ••{last4} previous-statement dialog: " + re.sub(r"\d{6,}", "#", popups_text)[:1500])
        selects = page.evaluate("""() => [...document.querySelectorAll('select, mat-select, [role=listbox], [role=combobox]')]
            .map(e => (e.getAttribute('aria-label')||e.id||e.className) + ': ' + (e.innerText||'').slice(0,300))""")
        _log(f"card ••{last4} previous-statement pickers: {selects}")
        s.dump(f"card-{last4}-previous-statement")
        from . import statements
        files = statements.download_all(page, last4, s.output_dir / "statements")
        _log(f"card ••{last4}: {len(files)} statement CSV(s) on disk")
        page.keyboard.press("Escape")
        page.wait_for_timeout(800)
    except Exception as exc:
        _log(f"card ••{last4} previous-statement probe: {exc!r}"[:200])


def _cards(s: _Snap) -> str:
    page = s.page
    if not page.locator(PILLS).count():
        target = s.open_menu_item("CARDS", CARD_ITEM)
        if not target:
            return "cards: no credit card menu item"
        wait_for_card_page(page, timeout=30)
    cards = _pill_last4(page)
    _log(f"credit cards listed: {len(cards)} ({', '.join('••' + c for c in cards)})")
    for i, last4 in enumerate(cards):
        if not s.time_left():
            break

        def one(i=i, last4=last4):
            pill = page.locator(PILLS).nth(i)
            if EYE.search(pill.get_attribute("class") or ""):
                raise RuntimeError("pill looks like an eye toggle; not clicked")
            if len(cards) > 1 and not _click(pill, f"card pill {i + 1}"):
                raise RuntimeError("pill click refused")
            wait_for_card_page(page, timeout=30)
            page.wait_for_timeout(2000)
            popups.dismiss(page)
            s.dump(f"card-{last4}")
            opened, why = _open_tab(page, _PAST_TAB_TEXT, "PAST")
            if opened:
                s.dump(f"card-{last4}-past")
                _previous_statement_probe(s, last4)
                _open_tab(page, _CURRENT_TAB_TEXT, "CURRENT", waits=(4, 3, 3))
            else:
                _log(f"card ••{last4} PAST tab not opened: {why}")

        s.step(f"card ••{last4}", one)
    return f"cards: {len(cards)} listed ({', '.join('••' + c for c in cards)})"


# --- 2. accounts and deposits -----------------------------------------------------

def _accounts(s: _Snap) -> str:
    target = s.open_menu_item("Accounts", ACCOUNT_ITEM)
    if not target:
        return "accounts: no savings/account item found"
    s.dump("accounts")
    return f"accounts: '{target}' saved"


def _detail_links(page):
    return page.locator("a, button, [role=button], span").filter(has_text=DETAIL_TEXT)


def _deposits(s: _Snap, max_details: int = 8) -> str:
    target = s.open_menu_item("Deposits", DEPOSIT_ITEM)
    if not target:
        return "deposits: no deposit item found"
    s.dump("deposits")
    try:
        n = min(_detail_links(s.page).locator("visible=true").count(), max_details)
    except Exception:  # noqa: BLE001
        n = 0
    _log(f"deposit detail links seen: {n}")
    done = 0
    for i in range(n):
        if not s.time_left():
            break

        def one(i=i):
            link = _detail_links(s.page).locator("visible=true").nth(i)
            if not _click(link, f"deposit detail {i + 1}"):
                raise RuntimeError("detail click refused")
            s.page.wait_for_timeout(4000)
            popups.dismiss(s.page)
            s.dump(f"deposit-{i + 1}")
            # back to the list the in-app way (never page.go_back())
            if not s.open_menu_item("Deposits", DEPOSIT_ITEM):
                raise RuntimeError("could not reopen the deposit list")
            return True

        if s.step(f"deposit detail {i + 1}", one):
            done += 1
    return f"deposits: '{target}' saved, {done} detail page(s)"


def snapshot(page, dump, output_dir, budget_s: float = 240.0) -> str:
    """Save page dumps of every credit card, accounts and deposits.
    Returns a short note for the run summary. Never raises."""
    try:
        s = _Snap(page, dump, output_dir, budget_s)
        notes = []
        for what, fn in (("cards", _cards), ("accounts", _accounts), ("deposits", _deposits)):
            note = s.step(what, fn, s)
            notes.append(note or f"{what}: failed")
        _log("; ".join(notes))
        return f"Snapshot: {s.saved} page(s) saved" + (f", {s.errors} step(s) failed" if s.errors else "") + "."
    except Exception as exc:  # noqa: BLE001
        try:
            _log(f"failed: {_short(exc)}")
        except Exception:  # noqa: BLE001
            pass
        return "Snapshot: failed (see the run log)."
