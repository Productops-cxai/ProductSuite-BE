"""Code checks on an AI draft before the agent sees it (PAYFLOW-286, FR-04 / FR-10) - no AI.

A draft that breaks one goes back to the AI with the problems (drafts.py), at most MAX_FIX_ATTEMPTS times; one that
still breaks them is replaced by a fixed, safe acknowledgment. Same idea as the workflow message checks
(workflow_suggestion/message_validator.py), whose patterns are reused here.

The word checks read English. In another language only the language-free ones apply (variables, amounts and
numbers, links, placeholders, emojis, the required wording).
"""

from __future__ import annotations

import re
from typing import Any

from app.modules.payflow.services.workflow_suggestion.message_validator import (
    _AGENCY_THREAT,
    _BANNED,
    _EMOJI,
    _NUMBER_RUN,
    _OFFERS,
    _PLACEHOLDER,
    _TYPED_ADDRESS,
    _TYPED_DATE,
    _VARIABLE,
    PHONE_DIGITS,
    PLAN_OPTION,
)

MAX_FIX_ATTEMPTS = 2  # after the first draft, one that breaks a rule is sent back this many times
MAX_WORDS = 250
LAWYER = "Attorney Representation"  # its answer may say "lawyer" / "attorney": that is who wrote

# A settlement, a discount or a lower amount: never offered, and not mentioned even to refuse one (FR-04).
_SETTLEMENT = re.compile(
    r"\b(?:settle\w*|settlement\w*|discount\w*|waiv\w*|write[- ]?offs?|written off|forgiv\w*|half)\b"
    r"|\b(?:reduc\w*|lower)\s+(?:the\s+)?(?:amount|balance|debt|sum|total)\b|\d+\s*%",
    re.IGNORECASE,
)
# Asking for a payment, when this answer must not (a lawyer, a stop request, a dispute, ...).
_PAYMENT_ASK = re.compile(
    r"\bpayment link\b|\bpay(?:ing)?\s+(?:it\s+)?(?:now|today|online|in full)\b|\bmake (?:a|your) payment\b"
    r"|\bpay (?:the|your) (?:full |outstanding |remaining )?balance\b",
    re.IGNORECASE,
)
# Saying a payment arrived or the balance is gone, when PayFlow's records show no payment.
_PAYMENT_CONFIRMED = re.compile(
    r"\b(?:we (?:have )?received your payment|your payment (?:has been|was|is) (?:received|confirmed|processed)"
    r"|thank you for your payment|(?:is|has been|was) (?:now )?paid in full"
    r"|balance (?:is|has been|was) (?:now )?(?:zero|cleared|paid(?: off)?)|(?:owe|owing) nothing)\b",
    re.IGNORECASE,
)
# Promises the team has not made and account changes nobody checked: approvals, refunds, more time or waiting,
# stopping contact or collection, setting up payments. However it is worded: "we will stop", "the calls will stop",
# "you won't receive any more calls", "no payment is needed while...", "we will start your payments".
_COMMITMENT = re.compile(
    r"\b(?:guarantee\w*|approved|extension"
    r"|(?:we|they|the team|our team|calls?|emails?|messages?|reminders?)(?: will|['’]ll) (?:stop|cease|no longer"
    r"|not contact|remove|cancel|close|delete|freeze|pause|hold|waive|refund|adjust|reduce|lower|extend|start"
    r"|set up|arrange|schedule)"
    r"|we(?: can| will|['’]ll| are happy to|['’]re happy to) wait\b(?! (?:for|to hear) (?:from you|(?:the|your) "
    r"(?:reply|response|answer)))"
    r"|(?:we|they|the team|our team)(?: will not|['’]ll not| won['’]t| will no longer) (?:ask|request|chase|call"
    r"|email|text|contact|pursue|collect)"
    r"|no (?:more|further) (?:calls?|emails?|messages?|texts?|letters?|reminders?|contact)"
    r"|you(?: will not|['’]ll not| won['’]t| will no longer) (?:receive|get|hear)"
    r"|no payment (?:is |will be )?(?:needed|required|due|expected)"
    r"|(?:do not|don['’]t|will not|won['’]t) (?:need|have) to (?:pay|make (?:a|any) payments?)"
    r" (?:anything|now|for now|yet|until|while|during)"
    r"|(?:is|are|will be) (?:now )?(?:on hold|paused|frozen|suspended)"
    r"|(?:has|have) been (?:closed|cancell?ed|removed|deleted|stopped|paused|put on hold|approved|refunded"
    r"|adjusted|reduced|lowered|extended|corrected))\b",
    re.IGNORECASE,
)
# Saying a payment plan or arrangement is in place ("your payments are all set up"), when PayFlow's records show none.
_ARRANGEMENT_CONFIRMED = re.compile(
    r"\byour (?:\w+ ){0,2}(?:plan|arrangement|payments|instalments|installments|agreement)"
    r" (?:is|are|has been|have been) (?:now |all )*(?:confirmed|set up|in place|arranged|scheduled|set|done)\b",
    re.IGNORECASE,
)
# Before a confirmation in the same sentence, it says it is not known: "we cannot confirm that your plan is in place".
_DENIAL = re.compile(
    r"\b(?:cannot|can['’]t|can not|unable to|not able to|could not|couldn['’]t|do not|don['’]t|does not"
    r"|doesn['’]t) (?:yet )?(?:confirm|see|show|find)",
    re.IGNORECASE,
)
_SIGN_BEFORE_VARIABLE = re.compile(r"[$€£]\s*\{\{")
# A typed amount, whole ("$1,250.00", "300 CAD", "100 $") so the AI is told exactly what to take out.
_AMOUNT = re.compile(
    r"[$€£]\s*\d(?:[\d,.]*\d)?|\b\d(?:[\d,.]*\d)?\s*(?:[$€£]|(?:CAD|USD|EUR|GBP|dollars?)\b)", re.IGNORECASE
)
# A number the AI typed itself ("take 600 off"): amounts and dates come from the variables.
_NUMBER = re.compile(r"\b\d(?:[\d,.]*\d)?\b")
MIN_NUMBER_DIGITS = 3  # "2 options" is fine, "600" is not


def check_draft(body: str, shown: dict[str, Any]) -> list[str]:
    """Problems with one draft, as sentences for the AI - [] when the agent may see it.

    `shown`: what the AI was given (drafts.write_draft) - its variables, payment_options, may_ask_for_payment,
    account facts, required_wording and intent.
    """
    if not body.strip():
        return ["The draft has no text."]
    problems: list[str] = []
    wording = list(shown.get("required_wording") or [])
    for required in wording:
        if _normal(required) not in _normal(body):
            problems.append(f'It leaves out the required wording: include "{required}" word for word.')
    # The required wording is the client's own legal text: the checks below are for the rest of the draft.
    text = _without(body, wording)
    for name in sorted(set(_VARIABLE.findall(text)) - set(shown.get("variables") or {})):
        problems.append(f"It uses {{{{{name}}}}}, which is not in variables: use only the variables given.")
    if _SIGN_BEFORE_VARIABLE.search(text):
        problems.append("It puts a currency sign before a variable: the variable already has it.")
    plain = _VARIABLE.sub(" ", text)  # what the AI typed itself

    for pattern, what in ((_AMOUNT, "an amount"), (_TYPED_DATE, "a date"), (_TYPED_ADDRESS, "a link or an email")):
        found = pattern.search(plain)
        if found:
            problems.append(f"It types {what} ('{found.group(0)}'): use a variable from variables, or leave it out.")
    undated = _AMOUNT.sub(" ", _TYPED_DATE.sub(" ", plain))  # told above, not again as a number
    number = next((m.group(0) for m in _NUMBER.finditer(undated) if _digits(m.group(0)) >= MIN_NUMBER_DIGITS), None)
    if any(_digits(run.group(0)) >= PHONE_DIGITS for run in _NUMBER_RUN.finditer(undated)):
        problems.append("It types a phone number or another long number: leave it out.")
    elif number:
        problems.append(f"It types the number '{number}': use a variable from variables, or leave it out.")
    placeholder = _PLACEHOLDER.search(plain)
    if placeholder:
        problems.append(f"It has the placeholder '{placeholder.group(0)}': write no placeholders.")
    if _EMOJI.search(plain):
        problems.append("It has an emoji or a symbol: use words only.")
    words = len(text.split())
    if words > MAX_WORDS:
        problems.append(f"It is {words} words long: keep it under 160.")

    allowed = {"lawyer", "attorney"} if shown.get("intent") == LAWYER else set()
    threat = next((m for m in _BANNED.finditer(plain) if m.group(0).lower() not in allowed), None)
    threat = threat or _AGENCY_THREAT.search(plain)
    if threat:
        problems.append(f"'{threat.group(0)}' sounds like a threat: remove it.")
    settlement = _SETTLEMENT.search(plain)
    if settlement:
        problems.append(f"It mentions '{settlement.group(0)}': do not mention a settlement, a discount or a lower "
                        "amount at all, not even to refuse one.")
    facts = shown.get("account") or {}
    offer = _unavailable_offer(plain, shown.get("payment_options") or [], bool(facts.get("payment_plan")))
    if offer:
        problems.append(f"It offers '{offer}', which this client does not have: offer only payment_options.")
    if not shown.get("may_ask_for_payment"):
        ask = _PAYMENT_ASK.search(plain)
        ask = ask.group(0) if ask else _unavailable_offer(plain, [], False)  # any way to pay is an ask here
        if ask:
            problems.append(f"It asks for a payment ('{ask}'), which this answer must not do.")
    confirmed = _stated(_PAYMENT_CONFIRMED, plain) if not facts.get("last_payment") else None
    if confirmed:
        problems.append(f"'{confirmed}' confirms a payment PayFlow's records do not show.")
    arranged = _stated(_ARRANGEMENT_CONFIRMED, plain) if not facts.get("payment_plan") else None
    if arranged:
        problems.append(f"'{arranged}' confirms a payment plan PayFlow's records do not show: say the team will "
                        "check.")
    promise = _COMMITMENT.search(plain)
    if promise:
        problems.append(f"'{promise.group(0)}' promises what the team has not decided: say the team will look "
                        "into it.")
    return problems


def _unavailable_offer(text: str, options: list[str], plan_customer: bool) -> str | None:
    """The words offering a way to pay the client does not have, else None (a customer on a plan may hear of it)."""
    for option, pattern in _OFFERS.items():
        if option in options or (option == PLAN_OPTION and plan_customer):
            continue
        found = pattern.search(text)
        if found:
            return found.group(0)
    return None


def _stated(pattern: re.Pattern[str], text: str) -> str | None:
    """The first words of `text` matching `pattern` that their sentence does not deny before them, else None."""
    for found in pattern.finditer(text):
        sentence = re.split(r"[.!?\n]", text[: found.start()])[-1]
        if not _DENIAL.search(sentence):
            return found.group(0)
    return None


def _without(text: str, wording: list[str]) -> str:
    """`text` without the required wording, found as the check finds it: any case, any spacing."""
    for required in wording:
        pattern = r"\s+".join(re.escape(word) for word in required.split())
        text = re.sub(pattern, " ", text, flags=re.IGNORECASE) if pattern else text
    return text


def _digits(text: str) -> int:
    return sum(ch.isdigit() for ch in text)


def _normal(text: str) -> str:
    return " ".join(text.lower().split())
