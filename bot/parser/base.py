import re
from abc import ABC, abstractmethod
from typing import TypedDict


class Transaction(TypedDict, total=False):
    date: str        # ISO format: 2025-06-01
    description: str
    amount: float    # always positive
    type: str        # "expense" (money out) or "income" (money in)


_TRANSIT = re.compile(r"\b(BUS|MRT|LRT|SIMPLYGO|TRANSIT|EZ-?LINK)\b", re.IGNORECASE)


def is_pending_transit_hold(tx: Transaction) -> bool:
    """A 10-cent card check from a bus or train tap.

    Tapping a card on public transport places a $0.10 pending charge that
    never posts; the real fare arrives later as its own row. Importing the
    hold would record a fare that was never paid.
    """
    return (
        tx.get("type", "expense") == "expense"
        and round(float(tx.get("amount", 0)), 2) == 0.10
        and bool(_TRANSIT.search(str(tx.get("description", ""))))
    )


class BaseParser(ABC):
    # Strings that identify this bank in the PDF text
    IDENTIFIERS: list[str] = []
    card_name: str = ""
    offset_account: str = "liabilities:creditcard:unknown"

    def detect(self, text: str) -> bool:
        upper = text.upper()
        return any(s.upper() in upper for s in self.IDENTIFIERS)

    @abstractmethod
    def parse(self, pdf_path: str) -> list[Transaction]:
        ...
