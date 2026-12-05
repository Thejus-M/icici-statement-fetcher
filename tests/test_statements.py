from pathlib import Path
import shutil

from src import statements

FIX = Path(__file__).parent / "fixtures" / "9999-sample.csv"


def test_parse_csv():
    rows = statements.parse_csv(FIX)
    assert [(r["date"], r["amount"]) for r in rows] == [("2026-08-13", -40.0), ("2026-08-22", 2293.0)]
    assert rows[0]["merchant"] == "UPI-1-MOT PARK ING LOT IN"
    assert all(r["status"] == "settled" and r["id"].startswith("icici-stmt-") for r in rows)


def test_ids_stable_and_overlap_dedup(tmp_path):
    shutil.copy(FIX, tmp_path / "9999-a.csv")
    shutil.copy(FIX, tmp_path / "9999-b.csv")
    rows = statements.read_all("9999", tmp_path)
    assert len(rows) == 2
    assert [r["id"] for r in rows] == [r["id"] for r in statements.parse_csv(FIX)]
