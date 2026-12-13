"""Shared support mailbox: read new mail into tickets and send ticket replies from the company's own address.

Backends (Integration.kind == "mailbox", config["provider"]):
  * gmail    — Gmail API with OAuth 2.0 (scope gmail.modify). The tenant registers a Google OAuth client and enters its
               client id/secret; an admin then clicks "Sign in with Google". Refresh token is stored encrypted.
  * outlook  — Microsoft Graph with OAuth 2.0 (Mail.ReadWrite, Mail.Send, offline_access). Works for Microsoft 365 and
               Outlook.com. The tenant registers an Entra app and enters its client id/secret (+ tenant id, default "common").
  * imap     — any IMAP + SMTP account (including Gmail with an app password). Password stored encrypted.

Flow
  * Every minute the worker enqueues `mailbox.poll`: unread inbox messages are turned into tickets (or comments when the
    subject carries the ticket tag "[#123]"), then marked read. Auto-replies, bulk mail and our own messages are skipped
    so two autoresponders can never loop.
  * A public (non-internal) comment on a ticket that came from a mailbox is emailed to the original sender as
    "Re: [#123] subject" from the mailbox address, through the same durable, idempotent sync queue as Freshdesk/Zendesk.
"""
from __future__ import annotations

import base64
import email
import email.policy
import email.utils
import imaplib
import json
import smtplib
import ssl
import time
import urllib.parse
from email.message import EmailMessage
from typing import Any

import httpx
from sqlalchemy.orm import Session

from ..config import get_settings
from ..core.errors import AppError, Unavailable
from ..models import Integration, Ticket, utcnow
from ..security.crypto import hmac_sign, hmac_verify

PROVIDERS = ("gmail", "outlook", "imap")
GOOGLE_AUTH = "https://accounts.google.com/o/oauth2/v2/auth"
GOOGLE_TOKEN = "https://oauth2.googleapis.com/token"  # noqa: S105 - endpoint URL, not a secret
GMAIL = "https://gmail.googleapis.com/gmail/v1/users/me"
GOOGLE_SCOPE = "https://www.googleapis.com/auth/gmail.modify"
MS_LOGIN = "https://login.microsoftonline.com"
GRAPH = "https://graph.microsoft.com/v1.0"
MS_SCOPE = "offline_access https://graph.microsoft.com/Mail.ReadWrite https://graph.microsoft.com/Mail.Send https://graph.microsoft.com/User.Read"
IMAP_PRESETS = {
    "gmail_app_password": {"imap_host": "imap.gmail.com", "imap_port": 993, "smtp_host": "smtp.gmail.com", "smtp_port": 587},
    "outlook_com": {"imap_host": "outlook.office365.com", "imap_port": 993, "smtp_host": "smtp.office365.com", "smtp_port": 587},
    "icloud": {"imap_host": "imap.mail.me.com", "imap_port": 993, "smtp_host": "smtp.mail.me.com", "smtp_port": 587},
    "yahoo": {"imap_host": "imap.mail.yahoo.com", "imap_port": 993, "smtp_host": "smtp.mail.yahoo.com", "smtp_port": 587},
}
CONFIG_KEYS = {"provider", "address", "display_name", "client_id", "ms_tenant", "imap_host", "imap_port", "smtp_host", "smtp_port",
               "username", "auto_acknowledge", "preset"}
MAX_PER_POLL = 25

_TRANSPORT_OVERRIDE: dict[str, httpx.BaseTransport] = {}  # tests inject fake HTTP transports
_IMAP_FACTORY: list = []  # tests inject a fake IMAP/SMTP factory: [(imap_factory, smtp_factory)]


# ---------------- config + secrets ----------------
def clean_config(cfg: dict, secret: str | None) -> tuple[dict, str | None]:
    """Validate the non-secret config; return (config, packed JSON secret)."""
    out = {k: v for k, v in (cfg or {}).items() if k in CONFIG_KEYS}
    prov = out.get("provider")
    if prov not in PROVIDERS:
        raise AppError("Choose Gmail, Outlook / Microsoft 365, or IMAP", code="validation_error")
    out["auto_acknowledge"] = bool(out.get("auto_acknowledge", True))
    if prov == "imap":
        out.update({k: v for k, v in IMAP_PRESETS.get(str(out.get("preset")), {}).items() if not out.get(k)})
        for k in ("imap_host", "smtp_host", "username"):
            if not str(out.get(k) or "").strip():
                raise AppError(f"IMAP mailbox needs {k.replace('_', ' ')}", code="validation_error")
        out["imap_port"], out["smtp_port"] = int(out.get("imap_port") or 993), int(out.get("smtp_port") or 587)
        out.setdefault("address", out["username"])
        if not secret:
            raise AppError("Enter the mailbox password (for Gmail, an app password)", code="validation_error")
        return out, json.dumps({"password": secret})
    if not str(out.get("client_id") or "").strip():
        raise AppError("Enter the OAuth client ID from your Google Cloud / Microsoft Entra app", code="validation_error")
    if not secret:
        raise AppError("Enter the OAuth client secret", code="validation_error")
    if prov == "outlook":
        out["ms_tenant"] = str(out.get("ms_tenant") or "common")
    return out, json.dumps({"client_secret": secret})


def _secret(db: Session, integ: Integration) -> dict:
    from .integrations import secret_of

    raw = secret_of(db, integ)
    try:
        return json.loads(raw)
    except ValueError:
        return {"password": raw}


def _save_secret(db: Session, integ: Integration, data: dict) -> None:
    from .integrations import rotate_credential

    rotate_credential(db, integ, json.dumps(data), actor_id=None)


# ---------------- OAuth ----------------
def redirect_uri() -> str:
    return get_settings().api_public_url.rstrip("/") + "/api/v1/integrations/mailbox/oauth/callback"


def oauth_start(integ: Integration) -> str:
    prov = integ.config.get("provider")
    if prov not in ("gmail", "outlook"):
        raise AppError("Only Gmail and Outlook mailboxes use sign-in", code="not_supported")
    payload = json.dumps({"i": str(integ.id), "o": str(integ.org_id), "e": int(time.time()) + 900}, separators=(",", ":"))
    state = base64.urlsafe_b64encode(payload.encode()).decode().rstrip("=") + "." + hmac_sign(_state_key(), payload)
    q: dict[str, str] = {"client_id": integ.config["client_id"], "redirect_uri": redirect_uri(), "response_type": "code", "state": state}
    if prov == "gmail":
        q.update(scope=GOOGLE_SCOPE, access_type="offline", prompt="consent", include_granted_scopes="true")
        if integ.config.get("address"):
            q["login_hint"] = integ.config["address"]
        return f"{GOOGLE_AUTH}?{urllib.parse.urlencode(q)}"
    q.update(scope=MS_SCOPE, response_mode="query", prompt="select_account")
    return f"{MS_LOGIN}/{urllib.parse.quote(integ.config.get('ms_tenant') or 'common')}/oauth2/v2.0/authorize?{urllib.parse.urlencode(q)}"


def _state_key() -> str:
    return "mailbox-oauth:" + get_settings().secret_key


def verify_state(state: str) -> dict:
    try:
        b64, sig = state.split(".", 1)
        payload = base64.urlsafe_b64decode(b64 + "=" * (-len(b64) % 4)).decode()
    except (ValueError, UnicodeDecodeError) as e:
        raise AppError("Invalid sign-in state", code="oauth_state_invalid") from e
    if not hmac_verify(_state_key(), payload, sig):
        raise AppError("Invalid sign-in state", code="oauth_state_invalid")
    data = json.loads(payload)
    if int(data["e"]) < time.time():
        raise AppError("The sign-in link expired; start again", code="oauth_state_expired")
    return data


def _token_url(integ: Integration) -> str:
    if integ.config.get("provider") == "gmail":
        return GOOGLE_TOKEN
    return f"{MS_LOGIN}/{urllib.parse.quote(integ.config.get('ms_tenant') or 'common')}/oauth2/v2.0/token"


def _http(name: str) -> httpx.Client:
    return httpx.Client(timeout=25, transport=_TRANSPORT_OVERRIDE.get(name))


def oauth_finish(db: Session, integ: Integration, code: str) -> None:
    sec = _secret(db, integ)
    form = {"grant_type": "authorization_code", "code": code, "redirect_uri": redirect_uri(),
            "client_id": integ.config["client_id"], "client_secret": sec["client_secret"]}
    if integ.config.get("provider") == "outlook":
        form["scope"] = MS_SCOPE
    with _http("oauth") as c:
        r = c.post(_token_url(integ), data=form)
    if r.status_code >= 400:
        raise Unavailable(f"Sign-in failed: {r.text[:200]}", code="oauth_exchange_failed")
    tok = r.json()
    if not tok.get("refresh_token"):
        raise Unavailable("The provider did not return offline access; remove the app's access in your account and try again",
                          code="oauth_no_refresh_token")
    _save_secret(db, integ, {**sec, "refresh_token": tok["refresh_token"]})
    _ACCESS.pop(str(integ.id), None)


_ACCESS: dict[str, tuple[str, float]] = {}


def _access_token(db: Session, integ: Integration) -> str:
    cached = _ACCESS.get(str(integ.id))
    if cached and cached[1] > time.time() + 60:
        return cached[0]
    sec = _secret(db, integ)
    if not sec.get("refresh_token"):
        raise Unavailable("Sign in to the mailbox first (Connect with Google / Microsoft)", code="mailbox_not_signed_in")
    form = {"grant_type": "refresh_token", "refresh_token": sec["refresh_token"], "client_id": integ.config["client_id"],
            "client_secret": sec["client_secret"]}
    if integ.config.get("provider") == "outlook":
        form["scope"] = MS_SCOPE
    with _http("oauth") as c:
        r = c.post(_token_url(integ), data=form)
    if r.status_code >= 400:
        raise Unavailable(f"Mailbox sign-in expired or was revoked; sign in again ({r.status_code})", code="mailbox_token_refresh_failed")
    tok = r.json()
    if tok.get("refresh_token") and tok["refresh_token"] != sec["refresh_token"]:  # Microsoft rotates refresh tokens
        _save_secret(db, integ, {**sec, "refresh_token": tok["refresh_token"]})
    _ACCESS[str(integ.id)] = (tok["access_token"], time.time() + int(tok.get("expires_in") or 3000))
    return tok["access_token"]


# ---------------- backends ----------------
class _Api:
    def __init__(self, db: Session, integ: Integration):
        self.db, self.integ, self.prov = db, integ, integ.config["provider"]

    def _r(self, method: str, url: str, **kw) -> httpx.Response:
        with _http(self.prov) as c:
            headers = {"authorization": f"Bearer {_access_token(self.db, self.integ)}", **kw.pop("headers", {})}
            r = c.request(method, url, headers=headers, **kw)
        if r.status_code == 429:
            raise Unavailable("Mailbox provider rate limited; will retry", code="integration_rate_limited")
        if r.status_code >= 400:
            raise Unavailable(f"Mailbox HTTP {r.status_code}: {r.text[:200]}", code="integration_error")
        return r

    def whoami(self) -> str:
        if self.prov == "gmail":
            return self._r("GET", f"{GMAIL}/profile").json()["emailAddress"]
        j = self._r("GET", f"{GRAPH}/me", params={"$select": "mail,userPrincipalName"}).json()
        return j.get("mail") or j.get("userPrincipalName") or ""

    def unread(self) -> list[tuple[str, bytes]]:
        out = []
        if self.prov == "gmail":
            ids = self._r("GET", f"{GMAIL}/messages", params={"q": "is:unread in:inbox -from:me", "maxResults": MAX_PER_POLL}).json()
            for m in ids.get("messages", []):
                raw = self._r("GET", f"{GMAIL}/messages/{m['id']}", params={"format": "raw"}).json()["raw"]
                out.append((m["id"], base64.urlsafe_b64decode(raw + "=" * (-len(raw) % 4))))
            return out
        j = self._r("GET", f"{GRAPH}/me/mailFolders/inbox/messages",
                    params={"$filter": "isRead eq false", "$top": MAX_PER_POLL, "$select": "id", "$orderby": "receivedDateTime"}).json()
        for m in j.get("value", []):
            out.append((m["id"], self._r("GET", f"{GRAPH}/me/messages/{m['id']}/$value").content))
        return out

    def mark_read(self, mid: str) -> None:
        if self.prov == "gmail":
            self._r("POST", f"{GMAIL}/messages/{mid}/modify", json={"removeLabelIds": ["UNREAD"]})
        else:
            self._r("PATCH", f"{GRAPH}/me/messages/{mid}", json={"isRead": True})

    def send(self, msg: EmailMessage) -> str:
        if self.prov == "gmail":
            raw = base64.urlsafe_b64encode(msg.as_bytes()).decode()
            return self._r("POST", f"{GMAIL}/messages/send", json={"raw": raw}).json().get("id", "")
        # Graph accepts a base64 MIME message on /sendMail with content-type text/plain.
        self._r("POST", f"{GRAPH}/me/sendMail", content=base64.b64encode(msg.as_bytes()), headers={"content-type": "text/plain"})
        return ""


class _Imap:
    def __init__(self, db: Session, integ: Integration):
        self.cfg, self.pw = integ.config, _secret(db, integ)["password"]

    def _imap(self):
        if _IMAP_FACTORY:
            return _IMAP_FACTORY[0][0](self.cfg)
        m = imaplib.IMAP4_SSL(self.cfg["imap_host"], int(self.cfg.get("imap_port") or 993), ssl_context=ssl.create_default_context(), timeout=25)
        m.login(self.cfg["username"], self.pw)
        return m

    def whoami(self) -> str:
        m = self._imap()
        try:
            m.select("INBOX", readonly=True)
        finally:
            m.logout()
        self._smtp().quit()
        return self.cfg.get("address") or self.cfg["username"]

    def unread(self) -> list[tuple[str, bytes]]:
        m = self._imap()
        try:
            m.select("INBOX")
            typ, data = m.uid("search", None, "UNSEEN")
            out = []
            for uid in (data[0].split() if typ == "OK" and data and data[0] else [])[:MAX_PER_POLL]:
                typ, parts = m.uid("fetch", uid, "(BODY.PEEK[])")
                raw = next((p[1] for p in parts or [] if isinstance(p, tuple)), None)
                if typ == "OK" and raw:
                    out.append((uid.decode(), raw))
            return out
        finally:
            m.logout()

    def mark_read(self, mid: str) -> None:
        m = self._imap()
        try:
            m.select("INBOX")
            m.uid("store", mid, "+FLAGS", r"(\Seen)")
        finally:
            m.logout()

    def _smtp(self):
        if _IMAP_FACTORY:
            return _IMAP_FACTORY[0][1](self.cfg)
        port = int(self.cfg.get("smtp_port") or 587)
        ctx = ssl.create_default_context()
        s = smtplib.SMTP_SSL(self.cfg["smtp_host"], port, context=ctx, timeout=25) if port == 465 else smtplib.SMTP(self.cfg["smtp_host"], port, timeout=25)
        if port != 465:
            s.starttls(context=ctx)
        s.login(self.cfg["username"], self.pw)
        return s

    def send(self, msg: EmailMessage) -> str:
        s = self._smtp()
        try:
            s.send_message(msg)
        finally:
            s.quit()
        return ""


def backend(db: Session, integ: Integration):
    return _Imap(db, integ) if integ.config.get("provider") == "imap" else _Api(db, integ)


# ---------------- ingest + send ----------------
def is_automated(msg: email.message.Message, own_address: str) -> bool:
    """True for mail we must never answer: our own messages, auto-replies, bounces, bulk and list mail."""
    sender = email.utils.parseaddr(str(msg.get("from") or ""))[1].lower()
    if not sender or (own_address and sender == own_address.lower()):
        return True
    if sender.startswith(("mailer-daemon@", "postmaster@", "no-reply@", "noreply@", "do-not-reply@", "donotreply@")):
        return True
    if str(msg.get("auto-submitted") or "no").lower() != "no":
        return True
    if str(msg.get("precedence") or "").lower() in ("bulk", "junk", "list", "auto_reply"):
        return True
    return any(msg.get(h) for h in ("x-autoreply", "x-autorespond", "list-id", "list-unsubscribe", "x-joltiq-sent"))


def poll(db: Session, integ: Integration) -> dict:
    from .integrations import ingest_email

    b = backend(db, integ)
    own = (integ.config.get("address") or "").lower()
    created = commented = skipped = 0
    for mid, raw in b.unread():
        msg = email.message_from_bytes(raw, policy=email.policy.default)  # type: ignore[arg-type]
        if is_automated(msg, own):
            skipped += 1
        else:
            res = ingest_email(db, integ.org_id, raw, mailbox=integ)
            if res["action"] == "created":
                created += 1
                if integ.config.get("auto_acknowledge", True):
                    _acknowledge(db, integ, res, msg)
            else:
                commented += 1
        b.mark_read(mid)  # mark only after the ticket/comment row is in this transaction
        db.flush()
    integ.last_sync_at = utcnow()
    return {"created": created, "commented": commented, "skipped": skipped}


def _acknowledge(db: Session, integ: Integration, res: dict, original: email.message.Message) -> None:
    from .integrations import queue_sync

    subject = f"[#{res['number']}] {str(original.get('subject') or 'Your request')[:200]}"
    body = (f"Hi,\n\nThanks for contacting us. We've opened ticket #{res['number']} and will reply here.\n"
            "Reply to this email to add details; keep the [#number] in the subject.")
    queue_sync(db, integ, "push", "email", res["ticket_id"],
               {"ticket_id": res["ticket_id"], "subject": subject, "body": body, "in_reply_to": str(original.get("message-id") or "")},
               f"mail-ack:{res['ticket_id']}")


def build_message(integ: Integration, to: str, subject: str, body: str, in_reply_to: str = "") -> EmailMessage:
    m = EmailMessage()
    addr = integ.config.get("address") or integ.config.get("username") or ""
    m["From"] = email.utils.formataddr((integ.config.get("display_name") or get_settings().product_name, addr))
    m["To"] = to
    m["Subject"] = subject
    m["Message-ID"] = email.utils.make_msgid(domain=(addr.split("@", 1)[1] if "@" in addr else None))
    m["Auto-Submitted"] = "auto-replied" if subject.startswith("[#") and "Thanks for contacting" in body else "no"
    m["X-JoltIQ-Sent"] = "1"  # loop guard: we never ingest our own messages
    if in_reply_to:
        m["In-Reply-To"] = in_reply_to
        m["References"] = in_reply_to
    m.set_content(body)
    return m


def recipient_of(t: Ticket) -> str | None:
    """Mailbox tickets carry external_ref = 'mail:<integration_id>:<sender address>'."""
    if not t.external_ref or not t.external_ref.startswith("mail:"):
        return None
    parts = t.external_ref.split(":", 2)
    return parts[2] if len(parts) == 3 else None


def send_for_job(db: Session, integ: Integration, req: dict) -> dict:
    t = db.get(Ticket, req["ticket_id"]) if req.get("ticket_id") else None
    to = req.get("to") or (recipient_of(t) if t else None)
    if not to:
        raise AppError("No customer address for this ticket", code="validation_error")
    subject = req.get("subject") or (f"Re: [#{t.number}] {t.subject}" if t else "Re: your request")
    mid = backend(db, integ).send(build_message(integ, to, subject, req["body"], req.get("in_reply_to", "")))
    return {"sent_to": to, "provider_message_id": mid}


def ser_extra(integ: Integration) -> dict[str, Any]:
    return {"redirect_uri": redirect_uri(), "oauth": integ.config.get("provider") in ("gmail", "outlook"),
            "presets": sorted(IMAP_PRESETS)}
