"""End-to-end tests for the import wizard, driving the real workflows module.

    python3 finance-site/test_import_wizard.py

The other import tests reproduce the pipeline by hand. That copy could not
notice that the import screen's Amortize button sent an action the server had
no code for, so every press failed with "Unknown action." These run the actual
wizard against a throwaway ledger, with only git and the AI stubbed out.
"""
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "finance-site"))

_tmp = Path(tempfile.mkdtemp())
(_tmp / "config.yaml").write_text(
    f"hledger:\n  journal_path: {_tmp / 'journal.hledger'}\n"
    "currency: SGD\nforce_current_year: false\nai:\n  provider: none\n"
)
_cwd = os.getcwd()
os.chdir(_tmp)
os.environ.pop("JOURNAL_PATH", None)
import workflows  # noqa: E402
os.chdir(_cwd)

workflows.git_ops.commit_and_push = lambda msg, files: (True, "")
JOURNAL = workflows.journal_path

HISTORY = """2026-09-01 Transfer from mum
    assets:bank:uob                         SGD 200.00
    income:unknown

2026-09-02 MYSTERY SHOP
    expenses:unknown                        SGD 12.00  ; TODO
    liabilities:creditcard:uob

2026-09-03 KOPITIAM
    expenses:food                           SGD 4.50
    liabilities:creditcard:uob
"""


def reset(history: str = HISTORY) -> None:
    JOURNAL.write_text(history)
    workflows.merchant_map._data.clear()
    workflows._wizards.clear()


def stage(txns, ai=None):
    """Open a wizard on these rows; `ai` stubs the AI's answers by index."""
    reset_ai(ai)
    wid = "w1"
    workflows._wizards[wid] = {
        "id": wid, "created": 1e18, "card_name": "UOB One Card",
        "offset_account": "liabilities:creditcard:uob",
        "raw_transactions": [dict(t) for t in txns],
        "auto_categorized": [], "pending": [], "confirmed": [], "todo": [],
        "current_idx": 0, "start_date": txns[0]["date"], "end_date": txns[-1]["date"],
    }
    return workflows.start_categorisation(wid)


def reset_ai(answers):
    c = workflows.categoriser
    if answers is None:
        c._client = None
        return
    c._client = object()
    c.suggest_many = lambda items, *a, **k: dict(answers)


# -- amortize ------------------------------------------------------------

def test_amortize_in_import_is_accepted_and_shown():
    reset()
    r = stage([{"date": "2026-11-14", "description": "GYM ANNUAL", "amount": 600.0,
                "type": "expense"}])
    assert r["step"] == "review", r
    r = workflows.tx_action("w1", "amortize", {"months": "12"})
    assert r["step"] == "review", r
    assert r["tx"]["amortize_months"] == 12, r


def test_amortized_row_is_written_as_prepaid_plus_monthly_entries():
    reset()
    stage([{"date": "2026-11-14", "description": "GYM ANNUAL", "amount": 600.0,
            "type": "expense"}])
    workflows.tx_action("w1", "category", {"account": "expenses:fitness"})
    workflows.tx_action("w1", "amortize", {"months": "3"})
    r = workflows.tx_action("w1", "confirm", {})
    assert r["step"] == "finish", r
    text = JOURNAL.read_text()
    assert "2026-11-14 GYM ANNUAL  ; prepaid" in text, text
    assert "assets:prepaid:fitness" in text, text
    for d in ("2026-11-14", "2026-12-14", "2027-01-14"):
        assert f"{d} GYM ANNUAL  ; amortize" in text, (d, text)
    assert text.count("expenses:fitness                        SGD 200.00") == 3, text


def test_amortized_import_is_still_recognised_as_a_duplicate():
    reset()
    stage([{"date": "2026-11-14", "description": "GYM ANNUAL", "amount": 600.0,
            "type": "expense"}])
    workflows.tx_action("w1", "category", {"account": "expenses:fitness"})
    workflows.tx_action("w1", "amortize", {"months": "3"})
    workflows.tx_action("w1", "confirm", {})
    assert workflows.writer.transaction_exists("2026-11-14", "GYM ANNUAL", 600.0)


def test_amortize_rejects_bad_months_and_income():
    reset()
    stage([{"date": "2026-11-14", "description": "GYM", "amount": 600.0, "type": "expense"}])
    for bad in ("", "1", "61", "abc", "nan"):
        r = workflows.tx_action("w1", "amortize", {"months": bad})
        assert r["step"] == "error", (bad, r)
    reset()
    stage([{"date": "2026-11-14", "description": "SALARY", "amount": 600.0, "type": "income"}])
    r = workflows.tx_action("w1", "amortize", {"months": "3"})
    assert r["step"] == "error", r


# -- placeholder accounts -------------------------------------------------

def test_placeholder_accounts_are_never_suggested_locally():
    reset()
    r = stage([{"date": "2026-11-14", "description": "Transfer from mum", "amount": 50.0,
                "type": "income"},
               {"date": "2026-11-15", "description": "MYSTERY SHOP", "amount": 9.0,
                "type": "expense"}])
    first = r["tx"]["ai_suggestion"]
    assert first is None, r
    r = workflows.tx_action("w1", "skip", {})
    assert r["tx"]["ai_suggestion"] is None, r


def test_ai_is_not_offered_and_cannot_return_a_placeholder():
    reset()
    seen = {}

    def fake(items, currency, accounts, examples):
        seen["accounts"], seen["examples"] = accounts, examples
        return {0: ("income:unknown", 0.99)}

    reset_ai({})
    workflows.categoriser.suggest_many = fake
    workflows._wizards["w1"] = {
        "id": "w1", "created": 1e18, "card_name": "UOB One Account",
        "offset_account": "assets:bank:uob",
        "raw_transactions": [{"date": "2026-11-14", "description": "ZZQX PTE",
                              "amount": 80.0, "type": "income"}],
        "auto_categorized": [], "pending": [], "confirmed": [], "todo": [],
        "current_idx": 0, "start_date": "2026-11-14", "end_date": "2026-11-14",
    }
    r = workflows.start_categorisation("w1")
    assert not any(a.endswith(":unknown") for a in seen["accounts"]), seen
    assert not any(e["account"].endswith(":unknown") for e in seen["examples"]), seen
    assert r["tx"]["ai_suggestion"] is None, r


def test_an_old_placeholder_merchant_rule_is_ignored():
    reset()
    workflows.merchant_map._data["KOPITIAM"] = "expenses:unknown"
    r = stage([{"date": "2026-11-14", "description": "KOPITIAM", "amount": 3.0,
                "type": "expense"}])
    assert r["step"] == "review", r  # not silently auto-filed
    assert r["tx"]["ai_suggestion"] == "expenses:food", r


def test_a_placeholder_is_never_saved_as_a_merchant_rule():
    reset()
    stage([{"date": "2026-11-14", "description": "ZZQX", "amount": 3.0, "type": "expense"}])
    workflows.tx_action("w1", "category", {"account": "expenses:unknown"})
    workflows.tx_action("w1", "confirm", {})
    assert "ZZQX" not in workflows.merchant_map._data, workflows.merchant_map._data


def test_real_choices_are_still_remembered():
    reset()
    stage([{"date": "2026-11-14", "description": "ZZQX", "amount": 3.0, "type": "expense"}])
    workflows.tx_action("w1", "category", {"account": "expenses:food"})
    workflows.tx_action("w1", "confirm", {})
    assert workflows.merchant_map._data.get("ZZQX") == "expenses:food"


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
