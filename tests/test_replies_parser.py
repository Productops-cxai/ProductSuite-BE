"""Reading an incoming email: text, quoted history, automatic mail, unsafe HTML, files."""

import io
import time
import zipfile
from email.message import EmailMessage

import pytest

from app.modules.payflow.services.replies.parser import (
    check_file,
    form_parts,
    message_key,
    parse_email,
)
from tests.replies_support import make_email

TO = ["r-token@reply.example"]


def parse(raw, **kwargs):
    return parse_email(raw if isinstance(raw, bytes) else raw.encode(), TO, **kwargs)


def raw(body: str, *headers: str, content_type="text/plain; charset=utf-8") -> bytes:
    lines = [
        "From: Jane Doe <Jane@Example.com>",
        "To: r-token@reply.example",
        "Subject: Re: Reminder",
        "Message-ID: <m1@mail.example>",
        f"Content-Type: {content_type}",
        "Content-Transfer-Encoding: 8bit",
        *headers,
    ]
    return ("\r\n".join(lines) + "\r\n\r\n" + body).encode()


def test_reads_the_usual_fields():
    mail = parse(
        raw(
            "Hi",
            "In-Reply-To: <a@x>",
            "References: <z@x> <a@x>",
            "Cc: other@example.com",
            "Date: Tue, 1 Dec 2026 10:00:00 -0500",
        )
    )
    assert (mail.from_email, mail.from_name) == ("jane@example.com", "Jane Doe")
    assert (mail.subject, mail.text, mail.message_id) == ("Re: Reminder", "Hi", "<m1@mail.example>")
    assert (mail.in_reply_to, mail.references) == ("<a@x>", ["<z@x>", "<a@x>"])
    assert mail.recipients == ["r-token@reply.example", "other@example.com"]
    assert mail.sent_at.isoformat() == "2026-12-01T10:00:00-05:00"


def test_html_only_email_gives_readable_text():
    mail = parse(raw("<p>Hi<br>there</p>", content_type="text/html; charset=utf-8"))
    assert mail.text == mail.new_text == "Hi\nthere"
    html = "<style>p{}</style><div>One &amp; two</div><ul><li>a</li><li>b</li></ul>"
    assert parse(raw(html, content_type="text/html")).text == "One & two\n- a\n- b"


def test_latin1_french_email_keeps_accents():
    message = (
        "From: =?iso-8859-1?Q?Ren=E9e?= <r@example.com>\r\n"
        "Subject: =?iso-8859-1?Q?R=E9ponse_=E0_votre_courriel?=\r\n"
        "Content-Type: text/plain; charset=iso-8859-1\r\n"
        "Content-Transfer-Encoding: 8bit\r\n\r\n"
    ).encode() + "J'ai déjà payé".encode("latin-1")
    mail = parse(message)
    assert mail.subject == "Réponse à votre courriel"
    assert (mail.text, mail.from_name) == ("J'ai déjà payé", "Renée")


def test_unknown_or_wrong_charset_still_gives_text():
    body = raw("placeholder", content_type="text/plain; charset=x-nonsense")
    assert parse(body.replace(b"placeholder", "déjà".encode())).text == "déjà"
    body = raw("placeholder", content_type="text/plain; charset=utf-8")
    assert parse(body.replace(b"placeholder", "déjà".encode("latin-1"))).text == "déjà"


QUOTES = {
    "gmail": "I paid.\n\nOn Tue, Dec 1, 2026 at 10:00 AM Collections <c@x.example>\nwrote:\n\n"
    "> Please pay\n> today",
    "apple": "I paid.\n\nSent from my iPhone\n\n"
    "> On Dec 1, 2026, at 10:00 AM, Collections <c@x.example> wrote:\n> \n> Please pay",
    "outlook": "I paid.\n\n________________________________\nFrom: Collections <c@x.example>\n"
    "Sent: Tuesday, December 1, 2026 10:00 AM\nTo: Jane\nSubject: Reminder\n\nPlease pay",
    "outlook_old": "I paid.\n\n-----Original Message-----\nFrom: Collections\n\nPlease pay",
    "french": "I paid.\n\nLe mar. 1 déc. 2026 à 10 h 00, Collections <c@x.example> a écrit\xa0:\n\n"
    "> Please pay",
    "french_outlook": "I paid.\n\nDe : Collections <c@x.example>\n"
    "Envoyé : mardi 1 décembre 2026 10:00\nÀ : Jane\n\nPlease pay",
}


@pytest.mark.parametrize("style", QUOTES)
def test_new_text_drops_quoted_history(style):
    mail = parse(raw(QUOTES[style]))
    assert mail.new_text.startswith("I paid.")
    for gone in ("Please pay", "c@x.example", "wrote", "écrit", "____", "Original"):
        assert gone not in mail.new_text
    assert "Please pay" in mail.text


def test_html_reply_drops_quoted_history():
    html = (
        '<div>I paid.</div><div class="gmail_quote"><div>On Tue, Dec 1, 2026 at 10:00 AM C '
        "&lt;c@x.example&gt; wrote:<br></div><blockquote>Please pay</blockquote></div>"
    )
    assert parse(raw(html, content_type="text/html")).new_text == "I paid."


def test_answers_between_the_quotes_are_kept():
    body = "On Dec 1, 2026 Collections wrote:\n> Did you pay?\nYes, on Monday.\n> How much?\n$50"
    assert parse(raw(body)).new_text == "Yes, on Monday.\n$50"


def test_ordinary_sentences_are_not_taken_for_a_quote():
    body = "On Monday I called.\nThe agent wrote:\nnothing.\nFrom: now on I will pay."
    assert parse(raw(body)).new_text == body


@pytest.mark.parametrize(
    "quote",
    [
        "On Tue, 1 Dec 2026 at 10:00 Collections <c@x.example> wrote:\n> Please pay",
        "________________________________\nFrom: Collections\nSent: Tuesday\nTo: Jane\n\nPlease pay",
        "-----Message d\u2019origine-----\nPlease pay",
    ],
)
def test_only_a_quote_means_no_words_of_their_own(quote):
    """Our own letter must not look like the customer's answer. It stays in the full text."""
    mail = parse(raw(quote))
    assert mail.new_text == ""
    assert "Please pay" in mail.text


@pytest.mark.parametrize("head", ["<head><meta charset=utf-8>", "<head><title>x</title>", "<head><style>p{}</style>"])
def test_html_without_closing_head_is_readable(head):
    mail = parse(raw(f"<html>{head}<body><p>I already paid</p></body></html>", content_type="text/html"))
    assert mail.text == "I already paid" and mail.html == "<p>I already paid</p>"


def test_unclosed_hidden_tag_ends_at_the_body():
    mail = parse(raw("<html><noscript>x<body><p>Paid</p>", content_type="text/html"))
    assert mail.text == "Paid"


def test_windows_apostrophe_under_the_latin1_label():
    body = raw("J?ai pay\xe9", content_type="text/plain; charset=iso-8859-1")
    body = body.replace("J?ai pay\xe9".encode(), b"J\x92ai pay\xe9")
    assert parse(body).text == "J\u2019ai pay\xe9"


@pytest.mark.parametrize("end", ["", ">", "-->"])
@pytest.mark.parametrize(
    "piece", ["<!--", "<!", "<?", "</", "<a ", "<a '", '<a b="', "<", "&", "<p>", "<style>", "<![", "</a ", "&#",
     "<br>", "<b> </b>", "<b></i>", "<svg></math>", "< ", "<a>", "<!-->"]
)
def test_crafted_html_is_read_quickly(piece, end):
    body = "<p>Hello</p>" + piece * (200_000 // len(piece)) + end
    started = time.monotonic()
    mail = parse(raw(body, content_type="text/html"))
    assert time.monotonic() - started < 4
    assert mail.text.startswith("Hello")


@pytest.mark.parametrize("piece", ["\n", " ", "\n ", "_", "-", "On 1 ", "On 1\n", "From: x\n", ">", "\xa0\n"])
def test_crafted_text_is_read_quickly(piece):
    started = time.monotonic()
    parse(raw("Hello" + piece * (200_000 // len(piece)) + "end"))
    assert time.monotonic() - started < 4


AUTOMATIC = {
    "ooo": ["Auto-Submitted: auto-replied"],
    "bounce": [],
    "precedence_bulk": ["Precedence: bulk"],
    "x_autoreply": ["X-Autoreply: yes"],
    "mailer_daemon": [],
    "empty_return_path": ["Return-Path: <>"],
}


@pytest.mark.parametrize("sample", AUTOMATIC)
def test_automatic_mail_detected(sample):
    message = raw("I am away", *AUTOMATIC[sample])
    if sample == "bounce":
        message = message.replace(b"text/plain; charset=utf-8", b"multipart/report; boundary=b")
    if sample == "mailer_daemon":
        message = message.replace(b"Jane@Example.com", b"MAILER-DAEMON@mail.example")
    assert parse(message).is_automatic is True


def test_empty_envelope_sender_is_automatic():
    assert parse(raw("Hi"), envelope_from="").is_automatic is True
    assert parse(raw("Hi"), envelope_from="jane@example.com").is_automatic is False


def test_person_writing_auto_in_subject_is_not_automatic():
    message = raw("Hi", "Auto-Submitted: no").replace(b"Re: Reminder", b"Automatic reply to you")
    assert parse(message).is_automatic is False


def test_script_and_remote_images_removed_from_html():
    html = (
        '<html><head><title>T</title></head><body onload="x()"><p style="color:red">Hi <b>you</b>'
        '<script>alert(1)</script><img src="http://track.example/p.gif"><svg onload=x()><b>s</b></svg>'
        '<a href="java\nscript:alert(1)">bad</a> <a href="https://ok.example/?a=1&amp;b=2">ok</a>'
        "<iframe src=//x></iframe><table><tr><td>1 &lt; 2"
    )
    clean = parse(raw(html, content_type="text/html")).html
    assert clean == (
        '<p>Hi <b>you</b><a>bad</a> <a href="https://ok.example/?a=1&amp;b=2" target="_blank" '
        'rel="noopener noreferrer">ok</a><table><tr><td>1 &lt; 2</td></tr></table></p>'
    )


def office(folder: str, *extra: str) -> bytes:
    data = io.BytesIO()
    with zipfile.ZipFile(data, "w") as archive:
        for name in ("[Content_Types].xml", f"{folder}/document.xml", *extra):
            archive.writestr(name, "x")
    return data.getvalue()


PDF, PNG, JPG = b"%PDF-1.7\n..", b"\x89PNG\r\n\x1a\n..", b"\xff\xd8\xff\xe0.."


@pytest.mark.parametrize(
    "name,content",
    [
        ("a.pdf", PDF),
        ("a.PNG", PNG),
        ("a.jpg", JPG),
        ("a.jpeg", JPG),
        ("a.docx", office("word")),
        ("a.xlsx", office("xl")),
        ("a.csv", "n,é".encode()),
        ("a.txt", "é".encode("latin-1")),
        ("a.csv", "n,v".encode("utf-16")),
    ],
)
def test_allowed_files(name, content):
    assert check_file(name, content) is None


@pytest.mark.parametrize(
    "name,content",
    [
        ("a.pdf", b"MZ\x90\x00"),
        ("a.docx", office("xl")),
        ("a.docx", b"PK broken"),
        ("a.docx", office("word", "word/vbaProject.bin")),
        ("a.txt", b"MZ\x90\x00\x03"),
        ("a.png", PDF),
    ],
)
def test_exe_renamed_to_pdf_refused(name, content):
    assert check_file(name, content) == "File content does not match its type"


def test_other_types_and_empty_files_refused():
    assert check_file("a.exe", b"MZ") == "This file type is not allowed"
    assert check_file("a.pdf.html", b"<p>") == "This file type is not allowed"
    assert check_file("a", b"x") == "This file type is not allowed"
    assert check_file("a.txt", b"") == "File is empty"


def test_oversized_file_refused_but_text_kept():
    mb = 1024 * 1024
    assert check_file("a.txt", b"x" * (10 * mb)) is None
    assert check_file("a.txt", b"x" * (10 * mb + 1)) == "File is larger than 10 MB"
    files = [(f"{n}.txt", b"x" * (9 * mb)) for n in "abc"]
    mail = parse(make_email(text="See attached", files=files))
    assert mail.text == "See attached"
    assert [f.refused_reason for f in mail.files] == [
        None,
        None,
        "Attachments are larger than 20 MB together",
    ]
    assert mail.files[2].content is None and mail.files[0].size == 9 * mb


def test_file_name_cannot_contain_a_path():
    files = [("../../a.pdf", PDF), ("C:\\x\\b.pdf", PDF), ("..", b"x"), ("n" * 300 + ".pdf", PDF)]
    names = [f.name for f in parse(make_email(files=files)).files]
    assert names[:3] == ["a.pdf", "b.pdf", "attachment"]
    assert len(names[3]) <= 200 and names[3].endswith(".pdf")


def test_forwarded_email_is_a_file_not_the_text():
    inner = EmailMessage()
    inner["Subject"] = "Old"
    inner.set_content("old text")
    outer = EmailMessage()
    outer["From"] = "jane@example.com"
    outer.set_content("See below")
    outer.add_attachment(inner)
    mail = parse(outer.as_bytes())
    assert mail.text == "See below"
    assert [f.refused_reason for f in mail.files] == ["This file type is not allowed"]


def test_database_unfriendly_characters_are_removed():
    mail = parse(raw("a\x00b").replace(b"Re: Reminder", b"x\x00\xff"))
    for value in (mail.text, mail.subject, mail.from_name or ""):
        assert "\x00" not in value
        value.encode("utf-8")


@pytest.mark.parametrize(
    "broken",
    [
        b"",
        b"\xff\xfe\x00garbage",
        b"From: <<<>@@\r\nTo: ,,,\r\nDate: nonsense\r\n\r\nHi",
        b"Content-Type: multipart/mixed; boundary=zz\r\n\r\n--zz\r\nContent-Type: text/",
        b"Content-Type: text/plain\r\nContent-Transfer-Encoding: base64\r\n\r\n!!!",
        b"From: =?utf-8?B?////?= <a@b.c>\r\nContent-Type: ;;;\r\n\r\nHi",
    ],
)
def test_broken_email_does_not_raise(broken):
    mail = parse(broken)
    assert mail.recipients[0] == TO[0]


def test_message_key_is_the_id_or_the_content():
    assert message_key(raw("Hi")) == "<m1@mail.example>"
    without = raw("Hi").replace(b"Message-ID: <m1@mail.example>\r\n", b"")
    assert message_key(without) == message_key(without) != message_key(without + b"!")
    long = raw("Hi").replace(b"m1@", b"m" * 400 + b"@")
    assert len(message_key(long)) <= 255


def test_form_parts_keeps_original_bytes():
    inner = b"Subject: x\r\n\r\n--inner\r\n\xe9\r\n\r\n"
    body = (
        b'--XX\r\nContent-Disposition: form-data; name="envelope"\r\n\r\n{"to":["a@b"]}\r\n'
        b'--XX\r\nContent-Disposition: form-data; name="email"\r\n\r\n' + inner + b"\r\n--XX--\r\n"
    )
    parts = form_parts('multipart/form-data; boundary="XX"', body)
    assert parts == {"envelope": b'{"to":["a@b"]}', "email": inner}
    assert form_parts("application/json", b"{}") == {}
