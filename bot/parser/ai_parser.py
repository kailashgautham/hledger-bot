"""Generic AI-powered parser — works with any bank's credit card statement."""
import base64
import json
import logging
import os
import re
import time

import pdfplumber  # type: ignore

from ..categoriser import _resolve_gemini_model, _resolve_groq_model
from ..state import match_card_name
from .base import BaseParser, Transaction, is_pending_transit_hold

logger = logging.getLogger(__name__)


class AIParser(BaseParser):
    IDENTIFIERS = []
    card_name = "Unknown"
    offset_account = "liabilities:creditcard:unknown"

    def __init__(self, config: dict):
        ai = config.get("ai", {})
        self.provider = ai.get("provider", "none")
        self.model_name = ai.get("model", "")
        self._cards = config.get("cards", [])
        self._client = self._init_client()
        self._vision_provider, self._vision_client = self._init_vision_client()
        self._config = config

    @property
    def available(self) -> bool:
        return self._client is not None

    @property
    def vision_available(self) -> bool:
        return self._vision_client is not None

    def _init_client(self):
        if self.provider == "gemini":
            try:
                import google.generativeai as genai  # type: ignore
                api_key = os.environ.get("GOOGLE_API_KEY")
                if not api_key:
                    return None
                genai.configure(api_key=api_key)
                self.model_name = _resolve_gemini_model(genai, self.model_name)
                if not self.model_name:
                    return None
                return genai.GenerativeModel(self.model_name)
            except ImportError:
                return None

        if self.provider == "groq":
            try:
                from groq import Groq  # type: ignore
                api_key = os.environ.get("GROQ_API_KEY")
                if not api_key:
                    return None
                client = Groq(api_key=api_key)
                self.model_name = _resolve_groq_model(client, self.model_name)
                if not self.model_name:
                    return None
                return client
            except ImportError:
                return None

        return None

    def _init_vision_client(self):
        """Groq currently has no vision-capable model on the free tier, so
        images always go through Gemini regardless of the configured text provider."""
        if self.provider == "gemini":
            return "gemini", self._client
        try:
            import google.generativeai as genai  # type: ignore
            api_key = os.environ.get("GOOGLE_API_KEY")
            if not api_key:
                return None, None
            genai.configure(api_key=api_key)
            return "gemini", genai.GenerativeModel("gemini-2.5-flash")
        except ImportError:
            return None, None

    def detect(self, text: str) -> bool:
        return self.available

    def parse_image(self, image_path: str) -> list[Transaction]:
        if not self.vision_available:
            logger.error("AIParser: no vision-capable AI provider configured (set GOOGLE_API_KEY)")
            return []

        with open(image_path, "rb") as f:
            b64 = base64.b64encode(f.read()).decode()

        prompt = self._extraction_prompt("<image>")
        for attempt in range(3):
            try:
                raw = self._call_vision(b64, prompt)
                return self._parse_response(raw)
            except Exception as exc:
                msg = str(exc)
                if attempt < 2 and ("429" in msg or "quota" in msg.lower() or "rate" in msg.lower()):
                    wait = 15 * (attempt + 1)
                    logger.warning("AIParser: rate limited, retrying in %ds…", wait)
                    time.sleep(wait)
                    continue
                logger.error("AIParser: image extraction failed: %s", exc)
                return []
        return []

    def _call_vision(self, b64_image: str, prompt: str) -> str:
        if self._vision_provider == "gemini":
            import PIL.Image
            import io
            img = PIL.Image.open(io.BytesIO(base64.b64decode(b64_image)))
            return self._vision_client.generate_content([prompt, img]).text

        raise RuntimeError("No vision-capable AI provider configured")

    def _extraction_prompt(self, content: str) -> str:
        body = f"\nStatement text:\n{content}" if content != "<image>" else ""
        year = self._current_year()
        return f"""Extract all transactions from this bank statement.

Return JSON only (no markdown fences):
{{
  "card_name": "full name of the card or account as printed on the statement",
  "bank_id": "short lowercase bank identifier (e.g. scb, dbs, ocbc, citi, uob, hsbc, posb, maybank)",
  "account_type": "credit or debit",
  "transactions": [
    {{"date": "YYYY-MM-DD", "description": "merchant name", "amount": 12.50, "type": "expense"}},
    {{"date": "YYYY-MM-DD", "description": "Salary", "amount": 5000.00, "type": "income"}},
    ...
  ]
}}

Rules:
- account_type: "credit" for credit cards, "debit" for debit cards, savings, or current accounts
- bank_id: the bank abbreviation only (not the card product name)
- amount is always a positive number
- type: "expense" for money going out (purchases, payments, fees, ATM withdrawals), "income" for money coming in (salary, transfers in, interest, cashback, refunds)
- For credit card statements: include expenses AND income (refunds/cashback); skip payment of the card bill itself
- For debit/bank statements: include ALL transactions — expenses (purchases, bills, transfers out) AND income (salary, transfers in, interest)
- THE STATEMENT IS FROM {year}. Every transaction date MUST be in {year} — if a row shows no year, or the year printed on the statement is cut off/unreadable, use {year}. Never guess 2023 or 2024.
- date must be ISO format YYYY-MM-DD; if a row has no date shown, inherit the last visible date above it (bank statements often show the date only on the first transaction of a day)
- description must be a clean, human-readable merchant or sender name:
  * Remove order IDs, booking codes, random alphanumeric suffixes (e.g. "AIRBNB * HMD2S4Q5EC" → "Airbnb")
  * Remove URL prefixes/domains (e.g. "WWW.TADA.GLOBAL" → "Tada", "WWW_CONTABO_COM" → "Contabo")
  * Remove payment prefixes (e.g. "fp*Food Panda" → "Food Panda", "Grab* A-98OLA4OGW3W" → "Grab")
  * Convert ALL CAPS to Title Case (e.g. "LUCKIN COFFEE" → "Luckin Coffee")
  * Keep well-known brand names as-is in proper casing (e.g. "McDonald's", "Airbnb", "Shopee"){body}"""

    @staticmethod
    def _current_year() -> int:
        from datetime import date

        return date.today().year

    def parse(self, pdf_path: str) -> list[Transaction]:
        try:
            with pdfplumber.open(pdf_path) as pdf:
                pages_text = "\n\n".join(
                    (p.extract_text() or "") for p in pdf.pages
                )
        except Exception as exc:
            logger.error("AIParser: could not open PDF: %s", exc)
            return []

        prompt = self._extraction_prompt(pages_text[:12000])

        for attempt in range(3):
            try:
                raw = self._call(prompt)
                return self._parse_response(raw)
            except Exception as exc:
                msg = str(exc)
                if attempt < 2 and ("429" in msg or "quota" in msg.lower() or "rate" in msg.lower()):
                    wait = 15 * (attempt + 1)
                    logger.warning("AIParser: rate limited, retrying in %ds…", wait)
                    time.sleep(wait)
                    continue
                logger.error("AIParser: extraction failed: %s", exc)
                return []
        return []

    def _call(self, prompt: str) -> str:
        if self.provider == "gemini":
            return self._client.generate_content(prompt).text

        if self.provider == "groq":
            resp = self._client.chat.completions.create(
                model=self.model_name,
                messages=[{"role": "user", "content": prompt}],
                temperature=0.0,
            )
            return resp.choices[0].message.content

        raise RuntimeError("No AI provider configured")

    def _parse_response(self, raw: str) -> list[Transaction]:
        text = raw.strip()
        text = re.sub(r"^```(?:json)?\s*", "", text)
        text = re.sub(r"\s*```$", "", text)
        data = json.loads(text)

        detected_name = data.get("card_name", "")
        self.card_name = detected_name or "Unknown"

        bank_id = re.sub(r"[^a-z0-9]+", "-", data.get("bank_id", "unknown").lower()).strip("-") or "unknown"
        account_type = data.get("account_type", "credit").lower()
        if account_type == "debit":
            self.offset_account = f"assets:bank:{bank_id}"
        else:
            self.offset_account = f"liabilities:creditcard:{bank_id}"

        # Allow config to override offset_account
        override = self._config_override(detected_name, account_type)
        if override:
            self.card_name = override["name"]
            self.offset_account = override.get("offset_account", self.offset_account)

        transactions: list[Transaction] = []
        for item in data.get("transactions", []):
            try:
                amount = abs(float(item["amount"]))
                if amount == 0:
                    continue
                tx_type = str(item.get("type", "expense")).lower()
                if tx_type not in ("expense", "income"):
                    tx_type = "expense"
                tx = Transaction(
                    date=item["date"],
                    description=str(item["description"]).strip(),
                    amount=round(amount, 2),
                    type=tx_type,
                )
            except (KeyError, ValueError, TypeError):
                continue
            if is_pending_transit_hold(tx):
                continue
            transactions.append(tx)

        return transactions

    def _config_override(self, detected: str, account_type: str) -> dict | None:
        """Return a matching card config entry if the user has defined one, else None.

        Matching is done against config cards with a consistent offset kind
        (debit -> assets:, credit -> liabilities:) first, so e.g. a "UOB"
        credit-card statement maps to `UOB One Card` and a "UOB" bank statement
        maps to `UOB One Account` even though both names contain "UOB".
        """
        if not detected:
            return None
        want = "assets:" if account_type == "debit" else "liabilities:"
        kind_names = [
            c["name"] for c in self._cards
            if (c.get("offset_account") or "").startswith(want)
        ]
        all_names = [c["name"] for c in self._cards]
        match = match_card_name(detected, kind_names)
        if match is None:
            match = match_card_name(detected, all_names)
        if match is None:
            return None
        for card in self._cards:
            if card["name"] == match:
                return card
        return None
