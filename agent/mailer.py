"""Gmail IMAP (read) and SMTP (send) using an app password."""
import email
import imaplib
import re
import smtplib
from email.header import decode_header, make_header
from email.message import EmailMessage
from email.utils import parseaddr

from .config import BOT_EMAIL, BOT_EMAIL_APP_PASSWORD, OWNER_EMAIL

WATCH_DOMAIN = OWNER_EMAIL.split("@")[-1].split(".", 1)[-1]  # e.g. mesaschool.co


def _dec(v):
    try:
        return str(make_header(decode_header(v or "")))
    except Exception:  # noqa: BLE001
        return v or ""


def _body(msg):
    if msg.is_multipart():
        html = None
        for part in msg.walk():
            ctype = part.get_content_type()
            if part.get("Content-Disposition", "").startswith("attachment"):
                continue
            payload = part.get_payload(decode=True)
            if not payload:
                continue
            text = payload.decode(part.get_content_charset() or "utf-8", "replace")
            if ctype == "text/plain":
                return text
            if ctype == "text/html" and html is None:
                html = text
        return re.sub(r"<[^>]+>", " ", html or "")
    payload = msg.get_payload(decode=True) or b""
    text = payload.decode(msg.get_content_charset() or "utf-8", "replace")
    return re.sub(r"<[^>]+>", " ", text) if msg.get_content_type() == "text/html" else text


def strip_quoted(text):
    """Drop the quoted earlier thread so old instructions are not re-read."""
    out = []
    for line in text.splitlines():
        if re.match(r"^\s*On .+wrote:\s*$", line) or line.startswith(">"):
            break
        out.append(line)
    return "\n".join(out).strip()


def fetch_recent(seen_ids, days=10):
    """Return new inbox messages (not in seen_ids) from the last few days."""
    if not BOT_EMAIL or not BOT_EMAIL_APP_PASSWORD:
        return []
    out = []
    M = imaplib.IMAP4_SSL("imap.gmail.com")
    M.login(BOT_EMAIL, BOT_EMAIL_APP_PASSWORD)
    try:
        M.select("INBOX")
        import datetime as _dt
        since = (_dt.date.today() - _dt.timedelta(days=days)).strftime("%d-%b-%Y")
        # Privacy: the bot inbox may be a personal Gmail, so only pilot-related mail is ever fetched.
        typ, data = M.search(None, f'(SINCE "{since}" FROM "{WATCH_DOMAIN}")')
        for num in (data[0].split() if data and data[0] else [])[-60:]:
            typ, hdr = M.fetch(num, "(BODY.PEEK[HEADER.FIELDS (MESSAGE-ID)])")
            mid = email.message_from_bytes(hdr[0][1]).get("Message-ID", "").strip() or f"num-{num.decode()}"
            if mid in seen_ids:
                continue
            typ, raw = M.fetch(num, "(BODY.PEEK[])")
            msg = email.message_from_bytes(raw[0][1])
            sender = parseaddr(msg.get("From", ""))[1].lower()
            auth = (msg.get("Authentication-Results", "") or "").lower()
            out.append({
                "message_id": mid,
                "from": sender,
                "from_display": _dec(msg.get("From", "")),
                "subject": _dec(msg.get("Subject", "")),
                "date": msg.get("Date", ""),
                "body": strip_quoted(_body(msg)),
                "auth_pass": ("dkim=pass" in auth) or ("spf=pass" in auth) or ("dmarc=pass" in auth),
                "references": msg.get("References", ""),
            })
    finally:
        try:
            M.logout()
        except Exception:  # noqa: BLE001
            pass
    return out


def send(to, subject, text, html=None, in_reply_to=None, references=None):
    if not BOT_EMAIL or not BOT_EMAIL_APP_PASSWORD:
        print("[mail] not configured; would send:", subject)
        return False
    msg = EmailMessage()
    msg["From"] = f"Anchorline Pilot <{BOT_EMAIL}>"
    msg["To"] = to if isinstance(to, str) else ", ".join(to)
    msg["Subject"] = subject
    if in_reply_to:
        msg["In-Reply-To"] = in_reply_to
        msg["References"] = ((references or "") + " " + in_reply_to).strip()
    msg.set_content(text)
    if html:
        msg.add_alternative(html, subtype="html")
    with smtplib.SMTP_SSL("smtp.gmail.com", 465) as s:
        s.login(BOT_EMAIL, BOT_EMAIL_APP_PASSWORD)
        s.send_message(msg)
    return True
