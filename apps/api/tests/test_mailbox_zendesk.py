"""Zendesk and shared-mailbox integrations end to end against LOCAL FIXTURES (fake Zendesk, Gmail and Graph HTTP APIs,
fake IMAP/SMTP). No real provider is contacted."""
from __future__ import annotations

import base64
import json
import urllib.parse
import uuid

import httpx
import pytest

pytestmark = pytest.mark.mocked


def drain(kinds=None):
    from joltiq.services.jobs import drain as d

    return d(kinds)


# ---------------- Zendesk ----------------
class FakeZendesk:
    def __init__(self):
        self.tickets = {501: {"id": 501, "subject": "VPN drops every hour", "description": "Laptop VPN disconnects", "status": "open",
                              "priority": "high", "updated_at": "2026-12-01T10:00:00Z"},
                        502: {"id": 502, "subject": "spam", "status": "deleted"}}
        self.puts: list[dict] = []

    def handler(self, req: httpx.Request) -> httpx.Response:
        assert base64.b64decode(req.headers["authorization"].split()[1]).decode() == "agent@acme.test/token:zd_tok_1"
        p = req.url.path
        if p == "/api/v2/users/me.json":
            return httpx.Response(200, json={"user": {"id": 9, "role": "admin", "email": "agent@acme.test"}})
        if p == "/api/v2/incremental/tickets/cursor.json":
            return httpx.Response(200, json={"tickets": list(self.tickets.values()), "after_cursor": "cur-1", "end_of_stream": True})
        if req.method == "PUT" and p.startswith("/api/v2/tickets/"):
            self.puts.append(json.loads(req.content))
            return httpx.Response(200, json={"ticket": {"id": 501}})
        return httpx.Response(404)


def test_zendesk_connect_pull_push(owner):
    from joltiq.services import integrations

    fake = FakeZendesk()
    integrations._TRANSPORT_OVERRIDE["zendesk"] = httpx.MockTransport(fake.handler)
    try:
        r = owner.post("/api/v1/integrations", json={"kind": "zendesk", "name": "Acme ZD",
                                                     "config": {"subdomain": "acme", "email": "agent@acme.test"}, "secret": "zd_tok_1"})
        assert r.status_code == 201, r.text
        i = r.json()
        assert "zd_tok_1" not in json.dumps(i)
        assert owner.post(f"/api/v1/integrations/{i['id']}/test").json()["result"]["ok"] is True
        assert owner.post(f"/api/v1/integrations/{i['id']}/sync").json()["queued"] is True
        drain(["integration.sync"])
        items = owner.get("/api/v1/tickets", params={"q": "VPN"}).json()["items"]
        assert len(items) == 1 and items[0]["external_ref"] == "zendesk:501" and items[0]["priority"] == "high"
        assert not owner.get("/api/v1/tickets", params={"q": "spam"}).json()["items"]  # deleted tickets skipped
        assert owner.get(f"/api/v1/integrations/{i['id']}").json()["sync_cursor"] == "cur-1"
        owner.post(f"/api/v1/tickets/{items[0]['id']}/comments", json={"body": "Updated the VPN client."})
        drain(["integration.sync"])
        assert fake.puts[-1] == {"ticket": {"comment": {"body": "Updated the VPN client.", "public": True}}}
    finally:
        integrations._TRANSPORT_OVERRIDE.clear()


def test_zendesk_requires_token(owner):
    r = owner.post("/api/v1/integrations", json={"kind": "zendesk", "name": "zd", "config": {"subdomain": "acme", "email": "a@b.co"}})
    assert r.status_code == 400


# ---------------- Gmail (OAuth + Gmail API) ----------------
def _raw(frm: str, subject: str, body: str, extra: str = "") -> bytes:
    return f"From: {frm}\r\nTo: help@acme.test\r\nSubject: {subject}\r\nMessage-ID: <{uuid.uuid4().hex}@x>\r\n{extra}Content-Type: text/plain\r\n\r\n{body}\r\n".encode()


class FakeGoogle:
    def __init__(self):
        self.inbox = {"m1": _raw("Dana <dana@customer.test>", "Outlook keeps crashing", "Since this morning."),
                      "m2": _raw("bot@customer.test", "Out of office", "Away", "Auto-Submitted: auto-replied\r\n")}
        self.unread = {"m1", "m2"}
        self.sent: list[bytes] = []
        self.token_forms: list[dict] = []

    def handler(self, req: httpx.Request) -> httpx.Response:
        u = req.url
        if u.host == "oauth2.googleapis.com":
            form = dict(urllib.parse.parse_qsl(req.content.decode()))
            self.token_forms.append(form)
            assert form["client_secret"] == "g-secret"
            if form["grant_type"] == "authorization_code":
                return httpx.Response(200, json={"access_token": "at1", "refresh_token": "rt1", "expires_in": 3600})
            return httpx.Response(200, json={"access_token": "at2", "expires_in": 3600})
        assert req.headers["authorization"].startswith("Bearer at")
        p = u.path.replace("/gmail/v1/users/me", "")
        if p == "/profile":
            return httpx.Response(200, json={"emailAddress": "help@acme.test"})
        if p == "/messages" and req.method == "GET":
            return httpx.Response(200, json={"messages": [{"id": m} for m in sorted(self.unread)]})
        if p.startswith("/messages/") and p.endswith("/modify"):
            self.unread.discard(p.split("/")[2])
            return httpx.Response(200, json={})
        if p == "/messages/send":
            self.sent.append(base64.urlsafe_b64decode(json.loads(req.content)["raw"]))
            return httpx.Response(200, json={"id": f"s{len(self.sent)}"})
        if p.startswith("/messages/"):
            mid = p.split("/")[2]
            return httpx.Response(200, json={"raw": base64.urlsafe_b64encode(self.inbox[mid]).decode()})
        return httpx.Response(404)


def test_gmail_mailbox_oauth_ingest_reply_and_loop_guard(app, owner):
    from conftest import ApiClient

    from joltiq.services import mailbox

    fake = FakeGoogle()
    t = httpx.MockTransport(fake.handler)
    mailbox._TRANSPORT_OVERRIDE.update({"oauth": t, "gmail": t})
    mailbox._ACCESS.clear()
    try:
        r = owner.post("/api/v1/integrations", json={"kind": "mailbox", "name": "Support Gmail",
                                                     "config": {"provider": "gmail", "client_id": "g-client"}, "secret": "g-secret"})
        assert r.status_code == 201, r.text
        iid = r.json()["id"]
        start = owner.post(f"/api/v1/integrations/{iid}/mailbox/oauth/start").json()
        q = dict(urllib.parse.parse_qsl(urllib.parse.urlparse(start["url"]).query))
        assert q["client_id"] == "g-client" and "gmail.modify" in q["scope"] and q["access_type"] == "offline"
        anon = ApiClient(app).c
        bad = anon.get("/api/v1/integrations/mailbox/oauth/callback", params={"state": q["state"] + "x", "code": "c"}, follow_redirects=False)
        assert bad.status_code == 400
        cb = anon.get("/api/v1/integrations/mailbox/oauth/callback", params={"state": q["state"], "code": "auth-code"}, follow_redirects=False)
        assert cb.status_code == 302 and "mailbox_connected=1" in cb.headers["location"], cb.text
        i = owner.get(f"/api/v1/integrations/{iid}").json()
        assert i["status"] == "connected" and i["config"]["address"] == "help@acme.test"
        assert "rt1" not in json.dumps(i) and "g-secret" not in json.dumps(i)

        owner.post(f"/api/v1/integrations/{iid}/sync")
        drain(["integration.sync"])
        assert not fake.unread  # both marked read
        items = owner.get("/api/v1/tickets", params={"q": "Outlook"}).json()["items"]
        assert len(items) == 1 and items[0]["external_ref"] == f"mail:{iid}:dana@customer.test"
        assert not owner.get("/api/v1/tickets", params={"q": "office"}).json()["items"]  # auto-reply skipped
        ack = fake.sent[-1].decode()
        assert "To: dana@customer.test" in ack and f"[#{items[0]['number']}]" in ack and "X-JoltIQ-Sent: 1" in ack

        # Customer replies in-thread (not a JoltIQ user or contact): becomes a comment on the same ticket.
        fake.inbox["m3"] = _raw("dana@customer.test", f"Re: [#{items[0]['number']}] Outlook keeps crashing", "It also happens in safe mode.")
        fake.unread.add("m3")
        owner.post(f"/api/v1/integrations/{iid}/sync")
        drain(["integration.sync"])
        tk = owner.get(f"/api/v1/tickets/{items[0]['id']}").json()
        assert tk["comments"][-1]["body"] == "It also happens in safe mode."

        # Public reply is emailed; internal note is not.
        n = len(fake.sent)
        owner.post(f"/api/v1/tickets/{items[0]['id']}/comments", json={"body": "Please try repairing Office.", "internal": True})
        owner.post(f"/api/v1/tickets/{items[0]['id']}/comments", json={"body": "Please try repairing Office."})
        drain(["integration.sync"])
        assert len(fake.sent) == n + 1
        out = fake.sent[-1].decode()
        assert "Subject: Re: [#" in out and "Please try repairing Office." in out and "To: dana@customer.test" in out
        # The refresh token is used after the cached access token is gone.
        mailbox._ACCESS.clear()
        owner.post(f"/api/v1/integrations/{iid}/test")
        assert fake.token_forms[-1]["grant_type"] == "refresh_token" and fake.token_forms[-1]["refresh_token"] == "rt1"
    finally:
        mailbox._TRANSPORT_OVERRIDE.clear()
        mailbox._ACCESS.clear()


# ---------------- IMAP / SMTP ----------------
class FakeImap:
    store = {b"1": _raw("lee@customer.test", "Printer jam", "Tray 2 jams.")}
    seen: set = set()

    def __init__(self, cfg):
        assert cfg["imap_host"] == "imap.gmail.com"

    def select(self, *_a, **_k):
        return "OK", [b"1"]

    def uid(self, cmd, *args):
        if cmd == "search":
            return "OK", [b" ".join(u for u in self.store if u not in self.seen)]
        if cmd == "fetch":
            return "OK", [(b"1 (BODY[] {1}", self.store[args[0]]), b")"]
        if cmd == "store":
            self.seen.add(args[0].encode() if isinstance(args[0], str) else args[0])
            return "OK", []
        raise AssertionError(cmd)

    def logout(self):
        pass


class FakeSmtp:
    sent: list = []

    def __init__(self, cfg):
        assert cfg["smtp_host"] == "smtp.gmail.com" and cfg["smtp_port"] == 587

    def send_message(self, m):
        FakeSmtp.sent.append(m)

    def quit(self):
        pass


def test_imap_app_password_mailbox(owner):
    from joltiq.services import mailbox

    mailbox._IMAP_FACTORY[:] = [(FakeImap, FakeSmtp)]
    FakeImap.seen, FakeSmtp.sent = set(), []
    try:
        r = owner.post("/api/v1/integrations", json={"kind": "mailbox", "name": "IMAP", "secret": "app-pass",
                                                     "config": {"provider": "imap", "preset": "gmail_app_password", "username": "help@acme.test"}})
        assert r.status_code == 201, r.text
        iid = r.json()["id"]
        assert owner.post(f"/api/v1/integrations/{iid}/test").json()["result"]["ok"] is True
        owner.post(f"/api/v1/integrations/{iid}/sync")
        drain(["integration.sync"])
        items = owner.get("/api/v1/tickets", params={"q": "Printer"}).json()["items"]
        assert len(items) == 1 and FakeImap.seen == {b"1"}
        assert FakeSmtp.sent and FakeSmtp.sent[-1]["To"] == "lee@customer.test"
    finally:
        mailbox._IMAP_FACTORY.clear()
