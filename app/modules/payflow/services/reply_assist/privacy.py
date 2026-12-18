"""Hide who the customer is before any text goes to the AI (Together / Groq) - code, no AI.

What PayFlow knows about the customer (name, email, phone numbers, account and case numbers, street address,
postal code, date of birth) is replaced wherever it appears, and so is anything that looks like an email address,
a web address or a long number (a phone, card or account number written another way). The AI is told to greet
the customer as {{first_name}}; the real name goes back in only when the draft is shown to the agent.

Not hidden: what customers write about their own situation ("I lost my job") - the AI needs it to answer.
Names are matched as whole words in any case, so a customer called "Will" also hides the word "will":
hiding too much is the safe side.
"""

from __future__ import annotations

import re
from typing import Any

CUSTOMER = "[customer name]"
EMAIL = "[email]"
LINK = "[link]"
NUMBER = "[number]"
REFERENCE = "[account number]"
ADDRESS = "[address]"
BIRTH_DATE = "[date of birth]"

# Shorter known values are not looked for: they would hide ordinary words.
MIN_NAME_CHARS = 2
MIN_REFERENCE_CHARS = 3
# A run of at least this many digits (spaces, dashes, dots, brackets between) is a phone, card or account number.
MIN_NUMBER_DIGITS = 7

_LINK = re.compile(r"\bhttps?://\S+|\bwww\.\S+", re.IGNORECASE)
_EMAIL = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
_NUMBER_RUN = re.compile(r"(?<![\w$€£])\+?\(?\d[\d\s().-]{5,}\d(?!\w)")
# Kept: dates ("2026-11-15", "15.11.2026") and amounts ("12450.00") are what the customer says, not who they are.
_DATE = re.compile(r"\d{4}-\d{1,2}-\d{1,2}|\d{1,2}[./-]\d{1,2}[./-]\d{2,4}")
_AMOUNT = re.compile(r"\d+\.\d{2}")


def identity_values(account: Any) -> list[tuple[str, str]]:
    """(value, what replaces it) for everything PayFlow knows that names the customer, longest first."""
    if account is None:
        return []
    found: dict[str, str] = {}

    def add(value: Any, label: str, min_chars: int) -> None:
        text = " ".join(str(value or "").split())
        if len(text) >= min_chars:
            found.setdefault(text.lower(), label)

    first, last = account.customer_first_name, account.customer_last_name
    for name in (account.customer_name, f"{first or ''} {last or ''}", first, last):
        add(name, CUSTOMER, MIN_NAME_CHARS)
        for word in re.split(r"[\s,]+", str(name or "")):
            add(word.strip(".'"), CUSTOMER, MIN_NAME_CHARS)
    for reference in (
        account.account_reference,
        account.case_reference,
        account.crm_case_id,
        account.debtor_id,
        account.client_reference_number,
    ):
        add(reference, REFERENCE, MIN_REFERENCE_CHARS)
    add(account.email, EMAIL, MIN_REFERENCE_CHARS)
    for phone in (account.phone_mobile, account.phone_work):
        add(phone, NUMBER, MIN_REFERENCE_CHARS)
    add(account.address_line1, ADDRESS, MIN_REFERENCE_CHARS)
    add(account.postal_code, ADDRESS, MIN_REFERENCE_CHARS)
    if account.date_of_birth:
        add(account.date_of_birth.isoformat(), BIRTH_DATE, MIN_REFERENCE_CHARS)
    return sorted(found.items(), key=lambda item: len(item[0]), reverse=True)


def mask(text: str | None, account: Any = None) -> str:
    """`text` with the customer's identity hidden. `account`: whose values to look for (None: patterns only)."""
    if not text:
        return ""
    # One pass for links and known values, so a label put in is never looked at again (a customer called
    # "Name" must not turn "[customer name]" into "[[customer name] name]"). Links win where both start: a payment
    # link carries a secret token, and a name inside one would leave half of it.
    values = identity_values(account)
    labels = dict(values)
    known = "|".join(re.escape(value) for value, _ in values)  # longest first: the longest one is taken
    pattern = _LINK.pattern + (rf"|(?<!\w)(?:{known})(?!\w)" if known else "")
    text = re.sub(pattern, lambda m: labels.get(m.group(0).lower(), LINK), text, flags=re.IGNORECASE)
    text = _EMAIL.sub(EMAIL, text)
    return _NUMBER_RUN.sub(_number, text)


def _number(match: re.Match) -> str:
    run = match.group(0)
    digits = sum(ch.isdigit() for ch in run)
    if digits < MIN_NUMBER_DIGITS or _DATE.fullmatch(run.strip()) or _AMOUNT.fullmatch(run.strip()):
        return run
    return NUMBER
