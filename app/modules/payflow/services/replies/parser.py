"""Reading an incoming email. Nothing in it is trusted, and nothing in it may raise."""

from __future__ import annotations

import hashlib
import html as html_lib
import io
import logging
import re
import zipfile
from dataclasses import dataclass, field
from datetime import datetime
from email import message_from_bytes, policy
from email.message import Message
from email.utils import getaddresses, parsedate_to_datetime
from html.parser import HTMLParser

logger = logging.getLogger("app.payflow.replies.parser")

MAX_FILE = 10 * 1024 * 1024
MAX_FILES_TOTAL = 20 * 1024 * 1024
MAX_FILES = 50
MAX_TEXT = 200_000
MAX_HTML = 5 * MAX_TEXT
MAX_DEPTH = 500
CONTENT_TYPES = {
    "pdf": "application/pdf",
    "png": "image/png",
    "jpg": "image/jpeg",
    "jpeg": "image/jpeg",
    "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    "xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    "csv": "text/csv",
    "txt": "text/plain",
}


@dataclass
class ParsedFile:
    name: str
    content_type: str
    size: int
    content: bytes | None  # empty when refused
    refused_reason: str | None = None


@dataclass
class ParsedEmail:
    message_id: str | None = None
    from_email: str = ""
    from_name: str | None = None
    recipients: list[str] = field(default_factory=list)
    subject: str = ""
    text: str = ""
    new_text: str = ""  # without the quoted history
    html: str | None = None  # sanitized
    in_reply_to: str | None = None
    references: list[str] = field(default_factory=list)
    is_automatic: bool = False
    sent_at: datetime | None = None
    files: list[ParsedFile] = field(default_factory=list)


# --- The webhook form --------------------------------------------------------------------


def form_parts(content_type: str, raw: bytes) -> dict[str, bytes]:
    """Fields of a multipart form, byte for byte (the email keeps its own character set)."""
    header = Message()
    header["Content-Type"] = content_type
    boundary = header.get_boundary()
    if not boundary:
        return {}
    parts: dict[str, bytes] = {}
    for chunk in (b"\r\n" + raw).split(b"\r\n--" + boundary.encode())[1:]:
        head, separator, body = chunk.partition(b"\r\n\r\n")
        name = re.search(rb'name="([^"]*)"', head)
        if separator and name:
            parts[name.group(1).decode("utf-8", "replace")] = body
    return parts


def message_key(raw_mime: bytes) -> str:
    """The same email delivered twice has the same key."""
    header = re.split(rb"\r?\n\r?\n", raw_mime, maxsplit=1)[0]
    found = re.search(rb"(?im)^message-id:\s*(<[^<>\s]+>)", header)
    if found and len(found.group(1)) <= 255:
        return found.group(1).decode("ascii", "replace")
    return "sha256:" + hashlib.sha256(found.group(1) if found else raw_mime).hexdigest()


# --- The email --------------------------------------------------------------------------


def _clean(value: str) -> str:
    """Only what the database can store: no NUL characters, no broken Unicode."""
    return value.replace("\x00", "").encode("utf-8", "replace").decode("utf-8")


def _header(message: Message, name: str) -> str:
    try:
        return _clean(" ".join(str(message.get(name) or "").split()))
    except Exception:  # noqa: BLE001 - a malformed header counts as missing
        return ""


def _addresses(message: Message, name: str) -> list[tuple[str, str]]:
    try:
        values = [str(v) for v in message.get_all(name, [])]
        return [(n, a.strip().lower()) for n, a in getaddresses(values) if "@" in a]
    except Exception:  # noqa: BLE001
        return []


def _content(part: Message) -> bytes:
    try:
        payload = part.get_payload(decode=True)
    except Exception:  # noqa: BLE001
        return b""
    return payload if isinstance(payload, bytes) else b""


def _decode(part: Message) -> str:
    data = _content(part)
    try:
        declared = part.get_content_charset() or "utf-8"
    except Exception:  # noqa: BLE001
        declared = "utf-8"
    if declared.lower() in ("iso-8859-1", "latin-1", "latin1"):
        declared = "cp1252"  # as browsers do: many mail apps mislabel it
    for charset in (declared, "utf-8"):
        try:
            return data.decode(charset)
        except (LookupError, UnicodeError, ValueError):
            continue
    return data.decode("cp1252", "replace")


def _leaves(message: Message, depth: int = 0):
    """Every single part. An email attached to this one counts as one part."""
    if message.get_content_maintype() == "multipart" and depth < 20:
        for part in message.get_payload() if message.is_multipart() else []:
            yield from _leaves(part, depth + 1)
    else:
        yield message


def _file_name(part: Message) -> str | None:
    try:
        name = part.get_filename()
    except Exception:  # noqa: BLE001
        name = "attachment"
    if name is None:
        return None
    name = re.split(r"[\\/]", _clean(str(name)))[-1]
    name = re.sub(r"[\x00-\x1f\x7f\"<>|:*?]", "", name).strip(" .")
    stem, dot, extension = name.rpartition(".")
    if len(name) > 200:
        name = f"{stem[:180]}.{extension[:10]}" if dot else name[:200]
    return name or "attachment"


def _is_file(part: Message) -> bool:
    return (
        part.get_content_disposition() == "attachment"
        or part.get_content_maintype() != "text"
        or part.get_content_type() not in ("text/plain", "text/html")
        or _file_name(part) is not None
    )


def _is_automatic(message: Message, from_email: str, envelope_from: str | None) -> bool:
    submitted = _header(message, "Auto-Submitted").lower()
    return_path = message.get("Return-Path")
    return (
        (submitted != "" and not submitted.startswith("no"))
        or message.get("X-Autoreply") is not None
        or message.get("X-Autorespond") is not None
        or _header(message, "Precedence").lower() in ("bulk", "junk", "auto_reply")
        or (return_path is not None and _header(message, "Return-Path") in ("", "<>"))
        or (envelope_from is not None and envelope_from.strip() in ("", "<>"))
        or message.get_content_type() == "multipart/report"
        or from_email.split("@")[0] in ("mailer-daemon", "postmaster")
    )


def parse_email(
    raw_mime: bytes, envelope_to: list[str], *, envelope_from: str | None = None
) -> ParsedEmail:
    message = message_from_bytes(raw_mime, policy=policy.default)
    sender = (_addresses(message, "From") or [("", "")])[0]
    recipients = [a.strip().lower() for a in envelope_to]
    for name in ("To", "Cc"):
        recipients += [address for _, address in _addresses(message, name)]
    ids = re.compile(r"<[^<>\s]+>")

    plain: list[str] = []
    html: list[str] = []
    files: list[ParsedFile] = []
    try:
        for part in _leaves(message):
            if _is_file(part):
                if len(files) < MAX_FILES:
                    files.append(_read_file(part, files))
            elif part.get_content_type() == "text/html":
                html.append(_decode(part))
            else:
                plain.append(_decode(part))
    except Exception:  # noqa: BLE001 - keep what was readable
        logger.exception("incoming email only partly readable")

    html_body = _clean("\n".join(html))
    text = _clean("\n".join(p for p in plain if p.strip())).replace("\r\n", "\n").strip()
    if not text and html_body:
        text = html_to_text(html_body)
    text = text[:MAX_TEXT]
    try:
        sent_at = parsedate_to_datetime(_header(message, "Date"))
    except (TypeError, ValueError, IndexError, OverflowError):
        sent_at = None
    return ParsedEmail(
        message_id=(ids.findall(_header(message, "Message-ID")) or [None])[0],
        from_email=sender[1][:320],
        from_name=_clean(sender[0]).strip()[:255] or None,
        recipients=list(dict.fromkeys(recipients)),
        subject=_header(message, "Subject")[:998],
        text=text,
        new_text=without_history(text),
        html=sanitize_html(html_body) if html_body and len(html_body) <= MAX_HTML else None,
        in_reply_to=(ids.findall(_header(message, "In-Reply-To")) or [None])[0],
        references=ids.findall(_header(message, "References"))[-50:],
        is_automatic=_is_automatic(message, sender[1], envelope_from),
        sent_at=sent_at,
        files=files,
    )


# --- Files -----------------------------------------------------------------------------


def _read_file(part: Message, earlier: list[ParsedFile]) -> ParsedFile:
    name = _file_name(part) or "attachment"
    content = _content(part)
    reason = check_file(name, content)
    stored = sum(f.size for f in earlier if f.content is not None)
    if reason is None and stored + len(content) > MAX_FILES_TOTAL:
        reason = "Attachments are larger than 20 MB together"
    return ParsedFile(
        name=name,
        content_type=content_type_of(name),
        size=len(content),
        content=None if reason else content,
        refused_reason=reason,
    )


def content_type_of(name: str) -> str:
    """From the checked file type, never from what the sender claims."""
    return CONTENT_TYPES.get(name.rpartition(".")[2].lower(), "application/octet-stream")


def _matches(extension: str, content: bytes) -> bool:
    if extension == "pdf":
        return b"%PDF-" in content[:1024]
    if extension == "png":
        return content.startswith(b"\x89PNG\r\n\x1a\n")
    if extension in ("jpg", "jpeg"):
        return content.startswith(b"\xff\xd8\xff")
    if extension in ("docx", "xlsx"):
        folder = "word/" if extension == "docx" else "xl/"
        try:
            names = zipfile.ZipFile(io.BytesIO(content)).namelist()
        except Exception:  # noqa: BLE001
            return False
        return any(n.startswith(folder) for n in names) and not any(
            n.lower().endswith("vbaproject.bin") for n in names  # macros are not docx / xlsx
        )
    # csv and txt: text has no NUL bytes, except as UTF-16.
    return b"\x00" not in content or content[:2] in (b"\xff\xfe", b"\xfe\xff")


def check_file(name: str, content: bytes) -> str | None:
    """Why a file is refused, or None when it is allowed."""
    extension = name.rpartition(".")[2].lower() if "." in name else ""
    if extension not in CONTENT_TYPES:
        return "This file type is not allowed"
    if not content:
        return "File is empty"
    if len(content) > MAX_FILE:
        return "File is larger than 10 MB"
    if not _matches(extension, content):
        return "File content does not match its type"
    return None


# --- Text ------------------------------------------------------------------------------

# Everything from here on is the earlier email (Outlook and similar).
_HISTORY = re.compile(
    r"^(?:-{2,} ?(?:Original Message|Message d['’]origine|Message original) ?-{2,}"
    r"|\*?(?:From|De) ?:\*? ?[^\n]+\n(?:[^\n]*\n){0,3}?\*?(?:Sent|Date|Envoyé) ?:)",
    re.IGNORECASE | re.MULTILINE,
)
# "On Tue, Dec 1, 2026 at 10:00 AM Name <address> wrote:", also broken over lines.
_ATTRIBUTION = re.compile(
    r"^(?:On (?=[^\n]*\d)[^\n]{0,300}(?:\n[^\n>]{0,200}){0,2}?\bwrote"
    r"|Le (?=[^\n]*\d)[^\n]{0,300}(?:\n[^\n>]{0,200}){0,2}?\ba écrit) ?:[ \t]*$",
    re.IGNORECASE | re.MULTILINE,
)


def without_history(text: str) -> str:
    """Only what the customer wrote now; empty when they only sent our email back."""
    new = re.sub(r"[  ]", " ", text)
    history = _HISTORY.search(new)
    if history:
        new = new[: history.start()]
    quote = _ATTRIBUTION.search(new)
    if quote:
        after = new[quote.end() :].lstrip()
        # Quoted with ">": answers may stand between the quotes. Otherwise all of it is old.
        new = new[: quote.start()] + ("\n" + after if after.startswith(">") else "")
    lines = [line for line in new.split("\n") if not line.lstrip().startswith(">")]
    while lines and not lines[-1].strip(" \t\r_"):  # blank, or the line Outlook draws
        lines.pop()
    return re.sub(r"\n{3,}", "\n\n", "\n".join(lines).strip())


_SKIPPED = {"script", "style", "title", "iframe", "object", "svg", "math", "noscript",
            "template", "textarea", "select"}  # fmt: skip
_BLOCKS = {"div", "tr", "li", "ul", "ol", "table", "blockquote", "h1", "h2", "h3", "h4", "h5",
           "h6", "pre", "hr"}  # fmt: skip
_ALLOWED = {"a", "b", "strong", "i", "em", "u", "p", "br", "span", "thead", "tbody", "td", "th",
            "code", *_BLOCKS}  # fmt: skip
_VOID = {"br", "hr"}


class _Reader(HTMLParser):
    """Base: skips everything inside tags that never hold visible text."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.out: list[str] = []
        self._skipping: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "body":  # whatever was left open before it ends here
            self._skipping.clear()
        elif tag in _SKIPPED:
            if len(self._skipping) < MAX_DEPTH:
                self._skipping.append(tag)
        elif not self._skipping:
            self.open(tag, attrs)

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag not in _SKIPPED and not self._skipping:
            self.open(tag, attrs)
            if tag not in _VOID:
                self.close_tag(tag)

    def handle_endtag(self, tag: str) -> None:
        if tag in self._skipping:
            while self._skipping.pop() != tag:
                pass
        elif not self._skipping:
            self.close_tag(tag)

    def handle_data(self, data: str) -> None:
        if not self._skipping:
            self.text(data)

    def open(self, tag: str, attrs: list[tuple[str, str | None]]) -> None: ...

    def close_tag(self, tag: str) -> None: ...

    def text(self, data: str) -> None: ...


class _TextReader(_Reader):
    def open(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "p":
            self.out.append("\n\n")
        elif tag == "br" or tag in _BLOCKS:
            self.out.append("\n- " if tag == "li" else "\n")

    def close_tag(self, tag: str) -> None:
        if tag == "p":
            self.out.append("\n\n")
        elif tag in _BLOCKS:
            self.out.append("\n")
        elif tag in ("td", "th"):
            self.out.append(" ")

    def text(self, data: str) -> None:
        self.out.append(re.sub(r"\s+", " ", data))


class _Sanitizer(_Reader):
    """Keeps plain formatting and safe links. No images, styles, classes or events."""

    def __init__(self) -> None:
        super().__init__()
        self._open: list[str] = []

    def open(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag not in _ALLOWED or len(self._open) >= MAX_DEPTH:
            return
        extra = ""
        if tag == "a":
            href = re.sub(r"[\x00-\x20]", "", dict(attrs).get("href") or "")
            if href.lower().startswith(("http://", "https://", "mailto:")):
                extra = (
                    f' href="{html_lib.escape(href, quote=True)}"'
                    ' target="_blank" rel="noopener noreferrer"'
                )
        self.out.append(f"<{tag}{extra}>")
        if tag not in _VOID:
            self._open.append(tag)

    def close_tag(self, tag: str) -> None:
        if tag in self._open:
            while True:
                last = self._open.pop()
                self.out.append(f"</{last}>")
                if last == tag:
                    break

    def text(self, data: str) -> None:
        self.out.append(html_lib.escape(data, quote=False))

    def result(self) -> str:
        return "".join(self.out) + "".join(f"</{tag}>" for tag in reversed(self._open))


def _tame(html: str) -> str:
    """Without comments, declarations and stray "<". ``HTMLParser`` needs hours for an email
    made of thousands of unclosed ones, so each character is looked at once here."""
    out: list[str] = []
    position, end_of_tag, comments = 0, -1, True
    while (start := html.find("<", position)) >= 0:
        out.append(html[position:start])
        if html.startswith("<!--", start):
            end = html.find("-->", start + 4) if comments else -1
            comments = end >= 0
            position = end + 3 if comments else start + 4
            continue
        if end_of_tag < start:
            end_of_tag = html.find(">", start)
            if end_of_tag < 0:
                position = start
                break
        following = html[start + 1 : start + 3]
        if following[:1] in ("!", "?"):
            position = end_of_tag + 1
        elif following.lstrip("/")[:1].isalpha():
            # A "<" inside a tag belongs to no real one.
            out.append("<" + html[start + 1 : end_of_tag].replace("<", "&lt;") + ">")
            position = end_of_tag + 1
        else:
            out.append("&lt;")
            position = start + 1
    out.append(html[position:].replace("<", "&lt;"))
    return "".join(out)


def html_to_text(html: str) -> str:
    reader = _TextReader()
    reader.feed(_tame(html[:MAX_HTML]))
    reader.close()
    text = re.sub(r"[ \t]+", " ", "".join(reader.out))
    text = re.sub(r"\n{3,}", "\n\n", re.sub(r" ?\n ?", "\n", text))
    return re.sub(r"\n+- ", "\n- ", text).strip()


def sanitize_html(html: str) -> str | None:
    reader = _Sanitizer()
    reader.feed(_tame(html))
    reader.close()
    return reader.result().strip() or None
