"""Web import & reconcile workflows — mirrors the Telegram bot's behaviour.

Reuses the bot's parser, categoriser, merchant map, state, writer and git
modules so the website produces identical journal output to the bot.
"""
import logging
import math
import os
import re
import secrets
import tempfile
import threading
import time
from datetime import date
from pathlib import Path

from bot.balances import account_balances, account_total
from bot.categoriser import Categoriser
from bot.config import journal_dir, load_config, merchant_map_path, state_path
from bot.git_ops import GitOps
from bot.local_categoriser import LocalCategoriser, is_placeholder
from bot.merchant_map import MerchantMap
from bot.parser import get_parser
from bot.parser.ai_parser import AIParser
from bot.state import StateManager
from bot.writer import JournalWriter

logger = logging.getLogger(__name__)

config = load_config()

state_mgr = StateManager(state_path(config))
merchant_map = MerchantMap(merchant_map_path(config))
categoriser = Categoriser(config)
writer = JournalWriter(config["hledger"]["journal_path"], config.get("currency", "SGD"))
git_ops = GitOps(str(journal_dir(config)), config["hledger"].get("git_branch", "main"))
journal_path = Path(config["hledger"]["journal_path"])
currency = config.get("currency", "SGD")

_lock = threading.Lock()
_wizards: dict[str, dict] = {}
WIZARD_TTL = 60 * 60  # 1 hour


def _budget_labels() -> dict[str, str]:
    """{label: account} from budgets.json — the user's own names for accounts.

    Best-effort: a missing or malformed file just means no extra synonyms.
    """
    try:
        from data import load_settings, settings_path
        settings = load_settings(settings_path(journal_path))
        return {
            str(cfg.get("label")): account
            for account, cfg in (settings.get("budgets") or {}).items()
            if isinstance(cfg, dict) and cfg.get("label")
        }
    except Exception as exc:  # pragma: no cover - defensive
        logger.warning("Could not read budget labels: %s", exc)
        return {}


def _local_categoriser(accounts: list[str]) -> LocalCategoriser:
    """Offline categoriser built from the journal as it stands right now."""
    try:
        text = journal_path.read_text() if journal_path.exists() else ""
    except OSError as exc:
        logger.warning("Could not read journal for local categorisation: %s", exc)
        text = ""
    return LocalCategoriser(text, accounts, _budget_labels())


# ------------------------------------------------------------------
# Import wizard
# ------------------------------------------------------------------


def _prune_wizards() -> None:
    now = time.time()
    for wid in [w for w, s in _wizards.items() if now - s["created"] > WIZARD_TTL]:
        _wizards.pop(wid, None)


def _get(wizard_id: str) -> dict:
    if not wizard_id:
        raise KeyError(wizard_id)
    wizard = _wizards.get(wizard_id)
    if not wizard:
        raise KeyError(wizard_id)
    return wizard


def _normalize_dates(transactions: list) -> None:
    if not config.get("force_current_year", True):
        return
    year = date.today().year
    for tx in transactions:
        d = tx.get("date")
        if isinstance(d, str) and len(d) == 10 and d[4] == "-":
            tx["date"] = f"{year}{d[4:]}"


def parse_statement(filename: str, data: bytes) -> dict:
    """Parse an uploaded image/PDF and stage a new wizard session."""
    is_pdf = filename.lower().endswith(".pdf")
    suffix = ".pdf" if is_pdf else ".jpg"
    with tempfile.NamedTemporaryFile(suffix=suffix, delete=False) as tmp:
        tmp.write(data)
        path = tmp.name

    try:
        if is_pdf:
            parser = get_parser(path, config)
            if not parser:
                return {"step": "error", "message": "Could not detect bank/card type in the PDF."}
            transactions = parser.parse(path)
            card_name, offset_account = parser.card_name, parser.offset_account
        else:
            ai_parser = AIParser(config)
            if not ai_parser.vision_available:
                return {"step": "error", "message": "Image parsing needs GOOGLE_API_KEY."}
            transactions = ai_parser.parse_image(path)
            card_name, offset_account = ai_parser.card_name, ai_parser.offset_account
    finally:
        try:
            os.unlink(path)
        except OSError:
            pass

    if not transactions:
        return {"step": "error", "message": "No transactions found in the file."}

    configured_names = [c["name"] for c in config.get("cards", [])]
    card_name = state_mgr.canonical_card_name(card_name, configured_names)

    _normalize_dates(transactions)

    last_date = state_mgr.get_last_date(card_name)
    new_txns = [
        t for t in transactions
        if not writer.transaction_exists(
            t["date"], t.get("original_description") or t["description"], t["amount"]
        )
    ]

    if not new_txns:
        return {
            "step": "none",
            "message": f"Everything in this statement was already imported "
                       f"(last seen {last_date or 'never'} for {card_name}).",
        }

    dates = [t["date"] for t in new_txns]
    start_date, end_date = min(dates), max(dates)

    with _lock:
        _prune_wizards()
        wid = secrets.token_hex(8)
        _wizards[wid] = {
            "id": wid,
            "created": time.time(),
            "card_name": card_name,
            "offset_account": offset_account,
            "raw_transactions": new_txns,
            "auto_categorized": [],
            "pending": [],
            "confirmed": [],
            "todo": [],
            "current_idx": 0,
            "start_date": start_date,
            "end_date": end_date,
        }

    return {
        "step": "card",
        "wizard_id": wid,
        "card_name": card_name,
        "offset_account": offset_account,
        "count": len(new_txns),
        "start_date": start_date,
        "end_date": end_date,
    }


def _review_view(wizard: dict) -> dict:
    idx = wizard["current_idx"]
    pending = wizard["pending"]
    if idx >= len(pending):
        return _finish_locked(wizard)
    tx = pending[idx]
    return {
        "step": "review",
        "wizard_id": wizard["id"],
        "total": len(pending),
        "current_idx": idx,
        "card_name": wizard["card_name"],
        "tx": {
            "description": tx["description"],
            "original_description": tx.get("original_description"),
            "amount": tx["amount"],
            "original_amount": tx.get("original_amount"),
            "date": tx["date"],
            "type": tx.get("type", "expense"),
            "ai_suggestion": tx.get("ai_suggestion"),
            "ai_confidence": tx.get("ai_confidence", 0.0),
            "amortize_months": tx.get("amortize_months"),
        },
        "ai_error": wizard.get("ai_error"),
    }


def start_categorisation(
    wizard_id: str,
    card_name: str | None = None,
    offset_account: str | None = None,
) -> dict:
    with _lock:
        wizard = _get(wizard_id)
        configured_names = [c["name"] for c in config.get("cards", [])]
        new_name = (card_name or "").strip()
        if new_name and new_name != wizard["card_name"]:
            wizard["card_name"] = state_mgr.canonical_card_name(new_name, configured_names)
            slug = re.sub(r"[^a-z0-9]+", "-", wizard["card_name"].lower()).strip("-")
            bank_slug = slug.split("-")[0]
            if wizard["offset_account"].startswith("assets:bank:"):
                wizard["offset_account"] = f"assets:bank:{bank_slug}"
            elif wizard["offset_account"].startswith("liabilities:creditcard:"):
                wizard["offset_account"] = f"liabilities:creditcard:{bank_slug}"

        new_offset = (offset_account or "").strip()
        if new_offset and new_offset != wizard["offset_account"]:
            wizard["offset_account"] = new_offset

        new_txns = wizard.pop("raw_transactions")
        # The AI is shown only real categories: offered expenses:unknown in the
        # list, or as an example of what the user files things under, it
        # happily picks it.
        accounts = [a for a in writer.get_accounts() if not is_placeholder(a)]
        examples = [e for e in writer.get_recent_examples(30)
                    if not is_placeholder(e["account"])][-10:]
        local = _local_categoriser(accounts)

        # Work out every suggestion we can without the network first, then ask
        # the AI once for whatever is left. Previously every row went straight
        # to the AI, one request each, so a long statement ran past the free
        # tier's rate limit and the rest of the import arrived with no
        # suggestions at all.
        staged: list[dict] = []
        needs_ai: list[int] = []
        for tx in new_txns:
            known_account = merchant_map.lookup(tx["description"])
            if is_placeholder(known_account):
                known_account = None  # an old rule saved before this was blocked
            if known_account and abs(tx.get("amount", 0)) < 6:
                wizard["auto_categorized"].append(
                    {**tx, "account": known_account, "status": "auto"}
                )
                continue

            suggestion = None
            if known_account:
                suggestion = (known_account, 0.99)
            else:
                guess = local.suggest(tx["description"], tx.get("type") == "income")
                if guess:
                    suggestion = guess

            entry = {
                **tx,
                "ai_suggestion": suggestion[0] if suggestion else None,
                "ai_confidence": suggestion[1] if suggestion else 0.0,
            }
            # Ask the AI only where local evidence is absent or weak, so a
            # confident local match never waits on a network call.
            if not suggestion or suggestion[1] < 0.9:
                needs_ai.append(len(staged))
            staged.append(entry)

        if needs_ai and categoriser.available:
            batch = [staged[i] for i in needs_ai]
            answers = categoriser.suggest_many(batch, currency, accounts, examples)
            for slot, idx in enumerate(needs_ai):
                answer = answers.get(slot)
                if not answer or is_placeholder(answer[0]):
                    continue
                account, confidence = answer
                # Keep the local guess unless the AI is more certain: local
                # evidence comes from this user's own ledger.
                if confidence >= staged[idx]["ai_confidence"]:
                    staged[idx]["ai_suggestion"] = account
                    staged[idx]["ai_confidence"] = confidence
        elif needs_ai and not categoriser.available:
            logger.warning(
                "AI categorisation unavailable; %d of %d rows rely on local matching only",
                len(needs_ai), len(staged),
            )

        # Brand names (Tesco, Uniqlo) can only come from the AI — no amount of
        # local matching invents them. If it could not answer, say so once with
        # the provider's own words instead of leaving blank rows unexplained.
        blank = sum(1 for e in staged if not e["ai_suggestion"])
        wizard["ai_error"] = categoriser.last_error if (blank and needs_ai) else None

        wizard["pending"].extend(staged)
        return _review_view(wizard)



def tx_action(wizard_id: str, action: str, payload: dict) -> dict:
    with _lock:
        wizard = _get(wizard_id)
        idx = wizard["current_idx"]
        pending = wizard["pending"]
        if not pending or idx >= len(pending):
            return _finish_locked(wizard)

        tx = pending[idx]

        if action == "confirm":
            suggested = tx.get("ai_suggestion")
            fallback = "income:unknown" if tx.get("type") == "income" else "expenses:unknown"
            account = suggested or fallback
            # Only remember a real choice. Confirming a row that had no
            # suggestion used to write a permanent rule sending that merchant
            # to expenses:unknown, so the mistake repeated on every later
            # import and got harder to notice each time.
            if suggested and not is_placeholder(suggested):
                merchant_map.save(tx["description"], account)
            wizard["confirmed"].append({**tx, "account": account, "status": "confirmed"})
            wizard["current_idx"] += 1

        elif action == "category":
            account = (payload.get("account") or "").strip()
            if not account:
                return {"step": "error", "message": "Account can't be empty."}
            tx["account"] = account
            tx["ai_suggestion"] = account
            if not is_placeholder(account):
                merchant_map.save(tx["description"], account)

        elif action == "name":
            new_name = (payload.get("description") or "").strip()
            if not new_name:
                return {"step": "error", "message": "Name can't be empty."}
            if "original_description" not in tx:
                tx["original_description"] = tx["description"]
            tx["description"] = new_name

        elif action == "edit":
            changed = False
            new_name = (payload.get("description") or "").strip()
            if new_name:
                if "original_description" not in tx:
                    tx["original_description"] = tx["description"]
                tx["description"] = new_name
                changed = True
            raw_date = (payload.get("date") or "").strip()
            if raw_date:
                if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", raw_date):
                    return {"step": "error", "message": "Date must be YYYY-MM-DD."}
                try:
                    date.fromisoformat(raw_date)
                except ValueError:
                    return {"step": "error", "message": "Date must be a valid YYYY-MM-DD date."}
                tx["date"] = raw_date
                changed = True
            raw_amt = payload.get("amount")
            if raw_amt is not None and str(raw_amt).strip():
                try:
                    amt = round(float(raw_amt), 2)
                    if amt <= 0:
                        raise ValueError
                except (TypeError, ValueError):
                    return {"step": "error", "message": "Amount must be a positive number."}
                tx["amount"] = amt
                tx.pop("original_amount", None)
                changed = True
            raw_type = (payload.get("type") or "").strip()
            if raw_type in ("expense", "income"):
                tx["type"] = raw_type
                changed = True
            if not changed:
                return {"step": "error", "message": "Nothing to edit."}

        elif action == "split":
            value = payload.get("value")
            original = tx.get("original_amount", tx["amount"])
            try:
                if isinstance(value, str) and value.strip().endswith("%"):
                    pct = float(value.strip()[:-1])
                    if not (0 < pct < 100):
                        raise ValueError
                    my_share = round(original * pct / 100, 2)
                else:
                    my_share = round(float(value), 2)
                    if my_share <= 0 or my_share >= original:
                        raise ValueError
            except (TypeError, ValueError):
                return {
                    "step": "error",
                    "message": f"Enter an amount less than {currency} {original:.2f}, or a percentage like 50%.",
                }
            tx["original_amount"] = original
            tx["amount"] = my_share

        elif action == "amortize":
            # The import screen has always offered this, but nothing here
            # handled it, so every press came back "Unknown action." The row
            # stays on screen marked "split over N months"; confirming it then
            # writes a prepaid entry plus one expense per month.
            if tx.get("type") == "income":
                return {"step": "error", "message": "Only expenses can be split over months."}
            try:
                months = float(str(payload.get("months", "")).strip())
                if not (math.isfinite(months) and 2 <= months <= 60):
                    raise ValueError
            except (TypeError, ValueError):
                return {"step": "error", "message": "Months must be a number from 2 to 60."}
            tx["amortize_months"] = months

        elif action == "skip":
            wizard["todo"].append({**tx, "account": None, "status": "todo"})
            wizard["current_idx"] += 1

        else:
            return {"step": "error", "message": "Unknown action."}

        return _review_view(wizard)


def _finish_locked(wizard: dict) -> dict:
    card_name = wizard["card_name"]
    offset_account = wizard["offset_account"]
    all_txns = wizard["auto_categorized"] + wizard["confirmed"]
    todo_txns = wizard["todo"]

    skipped = writer.append_transactions(all_txns, offset_account)

    success, err, commit_msg = True, "", None
    if all_txns:
        start_date = wizard["start_date"]
        end_date = wizard["end_date"]
        configured_names = [c["name"] for c in config.get("cards", [])]
        state_mgr.set_last_date(end_date, card_name, configured_names)
        jdir = journal_dir(config)
        files = [
            str(journal_path.relative_to(jdir)),
            "merchant_map.json",
            "state.json",
        ]
        commit_msg = f"Add transactions {start_date} to {end_date} [{card_name}]"
        success, err = git_ops.commit_and_push(commit_msg, files)

    account_totals: dict[str, float] = {}
    for tx in all_txns:
        acc = tx.get("account") or "expenses:unknown"
        account_totals[acc] = account_totals.get(acc, 0.0) + tx["amount"]

    summary = {
        "auto_count": len(wizard["auto_categorized"]),
        "confirmed_count": len(wizard["confirmed"]),
        "todo_count": len(todo_txns),
        "dup_count": len(skipped),
        "account_totals": account_totals,
        "commit": commit_msg,
        "success": success,
        "error": err or None,
    }
    _wizards.pop(wizard["id"], None)
    return {"step": "finish", "summary": summary}


# ------------------------------------------------------------------
# Account balance reconciliation (bot /reconcile parity)
# ------------------------------------------------------------------


def _balances() -> dict:
    text = journal_path.read_text() if journal_path.exists() else ""
    return account_balances(text)


def reconcile_accounts() -> dict:
    balances = _balances()
    accounts = [
        a for a in sorted(balances) if a.startswith(("assets:", "liabilities:"))
    ]
    reconciled = state_mgr.get_reconciled()
    items = []
    for acc in accounts:
        total = account_total(balances, acc, currency)
        rec = reconciled.get(acc)
        items.append({
            "account": acc,
            "total": round(total, 2),
            "reconciled": rec is not None,
            "matches": bool(rec) and abs(total - rec["balance"]) < 0.005,
            "last_date": (rec or {}).get("date"),
            "last_balance": (rec or {}).get("balance"),
        })
    return {"currency": currency, "accounts": items}


def reconcile_submit(account: str, actual: float) -> dict:
    computed = account_total(_balances(), account, currency)
    return {
        "account": account,
        "computed": round(computed, 2),
        "actual": round(actual, 2),
        "diff": round(actual - computed, 2),
    }


def reconcile_settle(account: str, actual: float, diff: float) -> dict:
    today = date.today().isoformat()
    settled = abs(diff) >= 0.005
    if settled:
        writer.append_reconciliation_entry(today, account, diff, actual)
    state_mgr.set_reconciled(account, actual, today)
    jdir = journal_dir(config)
    files = [str(journal_path.relative_to(jdir)), "state.json"]
    success, err = git_ops.commit_and_push(f"Reconcile {account} ({today})", files)
    return {
        "account": account,
        "actual": round(actual, 2),
        "diff": round(diff, 2),
        "settled": settled,
        "date": today,
        "success": success,
        "error": err or None,
    }


def accounts_list() -> list[str]:
    return writer.get_accounts()


def tx_add(data: dict) -> dict:
    date_str = data.get("date", "")
    description = data.get("description", "")
    amount = float(data.get("amount", 0))
    account = data.get("account", "")
    offset_account = data.get("offset_account", "")
    if not all([date_str, description, amount, account, offset_account]):
        return {"success": False, "message": "All fields are required."}
    tx = {
        "date": date_str,
        "description": description,
        "amount": amount,
        "account": account,
    }
    if account.startswith("income:"):
        tx["type"] = "income"
    skipped = writer.append_transactions([tx], offset_account)
    if skipped:
        return {"success": False, "message": "Duplicate — already in journal."}
    jdir = journal_dir(config)
    files = [str(journal_path.relative_to(jdir))]
    success, err = git_ops.commit_and_push(f"Add transaction {date_str}", files)
    return {"success": success, "message": err or None}


def tx_edit(data: dict) -> dict:
    line_no = data.get("line_no") or None
    if line_no is not None:
        line_no = int(line_no)
    date_str = data.get("date", "")
    description = data.get("description", "")
    amount = float(data.get("amount", 0))
    changes: dict = {}
    if data.get("new_description"):
        changes["description"] = data["new_description"]
    if data.get("new_date"):
        changes["date"] = data["new_date"]
    if data.get("new_amount") not in (None, ""):
        changes["amount"] = float(data["new_amount"])
    if data.get("account"):
        changes["account"] = data["account"]
    if data.get("offset_account"):
        changes["offset_account"] = data["offset_account"]
    if data.get("posting1"):
        changes["posting1"] = data["posting1"]
    if data.get("posting2"):
        changes["posting2"] = data["posting2"]
    if not changes:
        return {"success": True, "message": "Nothing changed."}
    found = writer.edit_transaction(date_str, description, amount, changes, line_no=line_no)
    if not found:
        return {"success": False, "message": "Transaction not found in journal."}
    jdir = journal_dir(config)
    files = [str(journal_path.relative_to(jdir))]
    success, err = git_ops.commit_and_push(
        f"Edit transaction {changes.get('date', date_str)}", files,
    )
    return {"success": success, "message": err or None}


def tx_delete(data: dict) -> dict:
    line_no = data.get("line_no") or None
    if line_no is not None:
        line_no = int(line_no)
    date_str = data.get("date", "")
    description = data.get("description", "")
    amount = float(data.get("amount", 0))
    found = writer.delete_transaction(date_str, description, amount, line_no=line_no)
    if not found:
        return {"success": False, "message": "Transaction not found in journal."}
    jdir = journal_dir(config)
    files = [str(journal_path.relative_to(jdir))]
    success, err = git_ops.commit_and_push(f"Delete transaction {date_str}", files)
    return {"success": success, "message": err or None}


def tx_amortize(data: dict) -> dict:
    line_no = data.get("line_no") or None
    if line_no is not None:
        line_no = int(line_no)
    date_str = data.get("date", "")
    description = data.get("description", "")
    amount = float(data.get("amount", 0))
    months = float(data.get("months", 0))
    if months < 2:
        return {"success": False, "message": "Need at least 2 months."}
    found = writer.amortize_transaction(date_str, description, amount, months, line_no=line_no)
    if not found:
        return {"success": False, "message": "Transaction not found in journal."}
    jdir = journal_dir(config)
    files = [str(journal_path.relative_to(jdir))]
    success, err = git_ops.commit_and_push(f"Amortize transaction {date_str}", files)
    return {"success": success, "message": err or None}


def last_change() -> dict:
    """Describe the most recent journal commit, so undo can say what it targets.

    Reverting blind is unacceptable on a ledger — the button has to name the
    commit it will undo. A revert is itself a commit, so an already-undone
    change is reported as such rather than offering to undo the undo.
    """
    try:
        import git  # imported lazily; only this endpoint needs it

        repo = git.Repo(str(journal_dir(config)))
        head = repo.head.commit
        subject = head.message.splitlines()[0].strip()
        return {
            "subject": subject,
            "date": head.committed_datetime.isoformat(),
            "is_revert": subject.startswith('Revert "'),
            "can_undo": True,
        }
    except Exception as exc:
        logger.warning("could not read last commit: %s", exc)
        return {"subject": None, "can_undo": False, "message": str(exc)}


def undo_last_change() -> dict:
    """git revert HEAD on the journal repo, then push."""
    success, err = git_ops.revert_last_commit()
    if not success:
        return {"success": False, "message": err or "Revert failed."}
    return {"success": True, "message": err or None}


def _shadowed(keys: list[str]) -> dict[str, str]:
    """Rules that can never fire, mapped to the rule that swallows them.

    lookup() returns the first key whose text appears in the description, and
    the file is written sorted, so matching order is alphabetical. A rule like
    GRAB therefore shadows GRABFOOD: any description containing GRABFOOD also
    contains GRAB, and GRAB is tested first. Silently mis-categorising every
    future import is exactly the failure this editor exists to catch.
    """
    result = {}
    for i, key in enumerate(keys):
        for earlier in keys[:i]:
            if earlier in key:
                result[key] = earlier
                break
    return result


def merchants_list() -> dict:
    merchant_map.reload()
    data = merchant_map.to_dict()
    keys = sorted(data)  # the order lookup() actually tests
    shadow = _shadowed(keys)
    return {
        "merchants": [
            {"pattern": k, "account": data[k], "shadowed_by": shadow.get(k)}
            for k in keys
        ],
        "accounts": writer.get_accounts(),
    }


def _commit_merchants(message: str) -> dict:
    success, err = git_ops.commit_and_push(message, ["merchant_map.json"])
    return {"success": success, "message": err or None}


def merchant_set(data: dict) -> dict:
    pattern = (data.get("pattern") or "").strip()
    account = (data.get("account") or "").strip()
    if not pattern or not account:
        return {"success": False, "message": "Pattern and account are required."}
    merchant_map.reload()
    # Renaming a rule is a delete plus a save, so the old key cannot linger.
    old = (data.get("old_pattern") or "").strip()
    if old and old.upper() != pattern.upper():
        merchant_map.delete(old)
    merchant_map.save(pattern, account)
    return _commit_merchants(f"Map {pattern.upper()} to {account}")


def merchant_delete(data: dict) -> dict:
    pattern = (data.get("pattern") or "").strip()
    if not pattern:
        return {"success": False, "message": "Pattern is required."}
    merchant_map.reload()
    if not merchant_map.delete(pattern):
        return {"success": False, "message": "That rule no longer exists."}
    return _commit_merchants(f"Remove merchant rule {pattern.upper()}")


def ai_status() -> dict:
    """Is the AI actually working? Makes a real request and reports the result."""
    return categoriser.status(probe=True)


# ── Budgets ───────────────────────────────────────────
# Fixed monthly limits, set here and stored in budgets.json beside the journal
# so they are versioned with the ledger. Nothing else writes them.

def budgets_list() -> dict:
    """Current limits, plus the expense accounts that could have one."""
    from data import load_settings, settings_path
    settings = load_settings(settings_path(journal_path))
    accounts = [a for a in writer.get_accounts() if a.startswith("expenses:")]
    items = [
        {"account": account, "limit": cfg["limit"], "label": cfg.get("label") or ""}
        for account, cfg in sorted(settings.get("budgets", {}).items())
    ]
    # Accounts with no limit yet, so the editor can offer them.
    have = {i["account"] for i in items}
    return {
        "budgets": items,
        "other_budget": settings.get("other_budget"),
        "accounts": accounts,
        "unset": [a for a in accounts if a not in have],
    }


def budgets_save(data: dict) -> dict:
    """Replace the stored limits with the ones given.

    Writes the whole budgets map rather than patching one entry, so the editor
    is the single source of truth and a removed row really is removed.
    """
    from data import SETTINGS_FILENAME, load_settings, settings_path
    import json as _json

    incoming = data.get("budgets")
    if not isinstance(incoming, list):
        return {"success": False, "message": "Expected a list of budgets."}

    budgets: dict[str, dict] = {}
    for row in incoming:
        if not isinstance(row, dict):
            continue
        account = str(row.get("account") or "").strip()
        if not account.startswith("expenses:"):
            return {"success": False, "message": f"{account or 'An account'} is not an expense account."}
        try:
            limit = float(row.get("limit"))
        except (TypeError, ValueError):
            return {"success": False, "message": f"The limit for {account} is not a number."}
        if limit <= 0:
            return {"success": False, "message": f"The limit for {account} must be above zero."}
        label = str(row.get("label") or "").strip()
        budgets[account] = {"limit": round(limit, 2),
                            "label": label or account.replace("expenses:", "").title()}

    other = data.get("other_budget")
    other_value = None
    if other not in (None, ""):
        try:
            other_value = round(float(other), 2)
        except (TypeError, ValueError):
            return {"success": False, "message": "The limit for Other is not a number."}
        if other_value <= 0:
            return {"success": False, "message": "The limit for Other must be above zero."}

    path = settings_path(journal_path)
    # Keep any keys this editor does not manage, such as exclude_from_spend.
    existing = {}
    if path.exists():
        try:
            existing = _json.loads(path.read_text())
        except Exception:
            logger.warning("%s was not valid JSON; rewriting it", path)
            existing = {}
    if not isinstance(existing, dict):
        existing = {}
    existing["budgets"] = {a: dict(c) for a, c in budgets.items()}
    if other_value is None:
        existing.pop("other_budget", None)
    else:
        existing["other_budget"] = other_value

    with _lock:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(_json.dumps(existing, indent=2, sort_keys=True) + "\n")
        success, err = git_ops.commit_and_push(
            f"Set monthly budgets ({len(budgets)} categories)", [SETTINGS_FILENAME])
    # Confirm what was actually stored, so the editor cannot drift from the file.
    saved = load_settings(path)
    return {
        "success": success,
        "message": err or None,
        "budgets": [
            {"account": a, "limit": c["limit"], "label": c.get("label") or ""}
            for a, c in sorted(saved.get("budgets", {}).items())
        ],
        "other_budget": saved.get("other_budget"),
    }


def budgets_suggest(data: dict) -> dict:
    """Propose limits from this ledger, for the user to review and edit.

    Nothing is written here. The editor fills itself with these numbers and the
    user saves them, so the limits that end up stored are ones they agreed to,
    not ones that appeared on their own.

    Categories whose typical month is below the threshold are not broken out at
    all — they fold into Other, which is what "Other" is for. A long tail of
    $4 rows is noise, not a budget.

    Typical month = median of completed months, so one unusual month neither
    raises nor sinks the bar, and months where a category saw no spending count
    as zero rather than being skipped, or a thing bought once a year would look
    like a monthly habit.
    """
    from statistics import median

    from data import load_settings, monthly_category_totals, settings_path

    try:
        threshold = float(data.get("threshold", 30))
    except (TypeError, ValueError):
        return {"success": False, "message": "The threshold is not a number."}
    if threshold < 0:
        return {"success": False, "message": "The threshold cannot be negative."}

    try:
        text = journal_path.read_text() if journal_path.exists() else ""
    except OSError as exc:
        return {"success": False, "message": f"Could not read the journal: {exc}"}

    settings = load_settings(settings_path(journal_path))
    excluded = settings.get("exclude_from_spend") or []

    def is_excluded(account: str) -> bool:
        return any(account == a or account.startswith(a + ":") for a in excluded)

    totals = monthly_category_totals(text, is_excluded)
    this_month = date.today().strftime("%Y-%m")
    done = [m for m in sorted(totals) if m < this_month]
    if not done:
        return {"success": False,
                "message": "There is no completed month in the journal yet to measure."}

    typical: dict[str, float] = {}
    for account in {a for m in done for a in totals[m]}:
        series = [totals[m].get(account, 0.0) for m in done]
        value = median(series)
        if value > 0:
            typical[account] = round(value, 2)

    big = {a: v for a, v in typical.items() if v >= threshold}
    small = {a: v for a, v in typical.items() if v < threshold}

    def round_up(value: float) -> float:
        """To the next 10, so a limit is a round number with a little headroom.

        A limit equal to the typical month would sit at 100% from the start.
        """
        step = 10.0
        return float(math.ceil(value / step) * step)

    items = [
        {"account": a,
         "limit": round_up(v),
         "typical": v,
         "label": a.replace("expenses:", "").replace(":", " · ").title()}
        for a, v in sorted(big.items(), key=lambda kv: -kv[1])
    ]
    # Everything below the threshold shares one limit, measured the same way:
    # the median of what those categories cost together each month, not the sum
    # of their individual medians, which would overstate a tail that never
    # peaks at once.
    tail = [sum(v for a, v in totals[m].items() if a in small) for m in done]
    other_typical = round(median(tail), 2) if tail else 0.0

    return {
        "success": True,
        "months": len(done),
        "threshold": threshold,
        "budgets": items,
        "other_budget": round_up(other_typical) if other_typical > 0 else None,
        "other_typical": other_typical,
        "folded": sorted(small),
    }
