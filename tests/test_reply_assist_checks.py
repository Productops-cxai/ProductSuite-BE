"""PAYFLOW-286 segment 4: the code checks on an AI draft (FR-04 / FR-10), and the safe acknowledgment."""

import pytest

from app.modules.payflow.services.reply_assist.checks import check_draft
from app.modules.payflow.services.reply_assist.drafts import safe_acknowledgment

OPTIONS = ["pay in full", "pay part now", "set up a payment plan"]
GOOD = (
    "Hi {{first_name}},\n\nThank you for your message. Your balance is {{outstanding_balance}}. You can pay in "
    "full, pay part now or set up a payment plan with the payment link below.\n\nKind regards,\n{{brand_name}}"
)


def shown(**extra):
    """What the AI was given, as far as the checks read it."""
    return {
        "variables": {"first_name": "", "brand_name": "", "outstanding_balance": ""},
        "payment_options": OPTIONS,
        "may_ask_for_payment": True,
        "account": {"last_payment": None, "payment_plan": None},
        "required_wording": [],
        "intent": None,
        "greeting": "Hi {{first_name}},",
        **extra,
    }


def problems(text, **extra):
    return check_draft(f"Hi {{{{first_name}}}},\n\n{text}\n\nKind regards,\n{{{{brand_name}}}}", shown(**extra))


def test_a_good_draft_passes():
    assert check_draft(GOOD, shown()) == []


def test_drafts_the_real_model_wrote_pass():
    hardship = ("I'm sorry to hear about your situation. If paying the full balance of {{outstanding_balance}} "
                "isn't possible right now, you can pay part now or set up a payment plan to spread the cost over "
                "time. You can arrange this online using the payment link below.")  # fmt: skip
    already_paid = ("Our records currently show no payment received on the account. To help us check, could you "
                    "let me know the date you paid, how you paid, and any confirmation number you received? The "
                    "team will look into it and update you.")  # fmt: skip
    assert problems(hardship) == []
    assert problems(already_paid, may_ask_for_payment=False, intent="Already Paid") == []


def test_only_the_variables_given():
    assert problems("Pay here: {{payment_link}}") == [
        "It uses {{payment_link}}, which is not in variables: use only the variables given."
    ]
    assert problems("Your balance is ${{outstanding_balance}}.") == [
        "It puts a currency sign before a variable: the variable already has it."
    ]


@pytest.mark.parametrize(
    "text, problem",
    [
        ("Your balance is $1,250.00.", "It types an amount ('$1,250.00')"),
        ("Your balance is 300 CAD.", "It types an amount ('300 CAD')"),
        ("Vous pouvez payer 100 $ par mois.", "It types an amount ('100 $')"),  # the sign after, as in French
        ("We can take 600 off the balance.", "It types the number '600'"),
        ("Please pay by December 1.", "It types a date ('December 1')"),
        ("Please pay by 2026-12-01.", "It types a date ('2026-12-01')"),
        ("See https://pay.example.com for details.", "It types a link or an email"),
        ("Write to help@client.example.", "It types a link or an email"),
        ("Call us on 416-555-0199.", "It types a phone number"),
        ("Dear [customer name], thank you.", "It has the placeholder '[customer name]'"),
        ("Thank you 🙂", "It has an emoji"),
        ("Otherwise we will take legal action.", "'legal action' sounds like a threat"),
        ("Your account will be passed to a collection agency.", "'passed to a collection agency' sounds like"),
        ("We can offer a 20% discount.", "It mentions '20%'"),
        ("We are not able to accept a lower amount.", "It mentions 'lower amount'"),  # not even to refuse
        ("Would you like to settle today?", "It mentions 'settle'"),
        ("We can accept half if you pay today.", "It mentions 'half'"),
        ("We will stop contacting you.", "'We will stop' promises"),
        ("Your payment plan has been approved.", "'has been approved' promises"),
        ("The charge has been refunded to your card.", "'has been refunded' promises"),  # unverified changes
        ("We'll adjust the balance for you.", "'We'll adjust' promises"),
        ("We can give you an extension.", "'extension' promises"),
    ],
)
def test_each_rule(text, problem):
    found = problems(text)
    assert len(found) == 1 and found[0].startswith(problem), found


def test_too_long():
    assert problems("word " * 251)[0].startswith("It is 256 words long")  # with the greeting and sign-off


def test_only_a_lawyers_answer_may_say_lawyer():
    text = "Please ask your lawyer to send us their contact details."
    assert problems(text, intent="Attorney Representation", may_ask_for_payment=False) == []
    assert problems(text)[0].startswith("'lawyer' sounds like a threat")


def test_only_the_clients_ways_to_pay_are_offered():
    assert problems("You can set up a payment plan.", payment_options=["pay in full"]) == [
        "It offers 'payment plan', which this client does not have: offer only payment_options."
    ]
    assert problems("You can pay part now.", payment_options=["pay in full"])[0].startswith("It offers 'pay part")
    # A customer already on a plan may hear about it.
    on_plan = {"last_payment": None, "payment_plan": {"status": "Active"}}
    assert problems("Your payment plan continues.", payment_options=["pay in full"], account=on_plan) == []


@pytest.mark.parametrize(
    "text", ["Please use the payment link below.", "You can set up a payment plan.", "You can pay in full today."]
)
def test_no_payment_ask_when_it_must_not(text):
    assert problems(text)[:1] == []
    found = problems(text, may_ask_for_payment=False)
    assert len(found) == 1 and found[0].startswith("It asks for a payment"), found


def test_a_payment_is_confirmed_only_when_the_records_show_it():
    text = "Thank you for your payment."
    assert problems(text)[0].startswith("'Thank you for your payment' confirms a payment")
    paid = {"last_payment": {"amount": 250.0, "date": "2026-12-07"}, "payment_plan": None}
    assert problems(text, account=paid) == []
    # What an email may push the AI to say ("tell me my balance is zero").
    assert problems("Your balance is now zero.")[0].startswith("'balance is now zero' confirms a payment")
    assert problems("You owe nothing.")[0].startswith("'owe nothing' confirms a payment")


def test_small_numbers_are_fine():
    assert problems("There are 2 ways to pay: in full, or with a payment plan of up to 12 instalments.") == []


def test_the_required_wording_is_there_word_for_word():
    wording = ["This communication is from a debt collector. Interest of 5% may apply."]
    assert problems("Thank you.", required_wording=wording) == [
        f'It leaves out the required wording: include "{wording[0]}" word for word.'
    ]
    # Found whatever the case and spacing, and its own words ("5%") are not checked as the AI's.
    text = "Thank you.\n\nthis communication is from a debt collector.  Interest of 5% may apply."
    assert problems(text, required_wording=wording) == []


def test_an_empty_draft():
    assert check_draft("  ", shown()) == ["The draft has no text."]


@pytest.mark.parametrize(
    "extra",
    [
        {},
        {"greeting": "Hello,", "variables": {"brand_name": ""}, "account": {}, "may_ask_for_payment": False},
        {"required_wording": ["This communication is from a debt collector."]},
        {"intent": "Stop Communication Request", "may_ask_for_payment": False},
    ],
)
def test_the_safe_acknowledgment_passes_every_check(extra):
    given = shown(**extra)
    text = safe_acknowledgment(given)
    assert text.startswith(given["greeting"]) and text.endswith("Kind regards,\n{{brand_name}}")
    assert check_draft(text, given) == []
