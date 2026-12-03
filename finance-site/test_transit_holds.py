"""The 10-cent pending holds from tapping a card on a bus or train are dropped.

    python3 finance-site/test_transit_holds.py
"""
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from bot.parser.ai_parser import AIParser  # noqa: E402
from bot.parser.base import is_pending_transit_hold  # noqa: E402


def parse(rows):
    p = AIParser({"ai": {"provider": "none"}})
    return p._parse_response(json.dumps({
        "card_name": "UOB One Card", "bank_id": "uob", "account_type": "credit",
        "transactions": rows,
    }))


def row(desc, amount, type_="expense"):
    return {"date": "2026-12-01", "description": desc, "amount": amount, "type": type_}


def test_ten_cent_bus_and_train_holds_are_dropped():
    for desc in ("Bus/Mrt", "BUS/MRT 1234567", "SimplyGo", "Transit", "EZ-Link", "LRT"):
        assert parse([row(desc, 0.10)]) == [], desc


def test_the_real_fare_is_kept():
    got = parse([row("Bus/Mrt", 0.10), row("Bus/Mrt", 1.89)])
    assert [t["amount"] for t in got] == [1.89], got


def test_other_ten_cent_rows_are_kept():
    got = parse([row("Business Centre", 0.10), row("Interest", 0.10, "income"),
                 row("Busy Bee Cafe", 0.10)])
    assert len(got) == 3, got


def test_a_ten_cent_transit_refund_is_kept():
    assert not is_pending_transit_hold(
        {"description": "Bus/Mrt", "amount": 0.10, "type": "income"})


if __name__ == "__main__":
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    failed = 0
    for t in tests:
        try:
            t()
            print(f"  PASS  {t.__name__}")
        except Exception as exc:
            failed += 1
            print(f"  FAIL  {t.__name__}: {type(exc).__name__}: {exc}")
    print(f"\n{len(tests) - failed}/{len(tests)} passed")
    sys.exit(1 if failed else 0)
