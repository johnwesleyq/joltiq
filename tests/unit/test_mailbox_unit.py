"""Database-free checks of the mailbox adapter: loop guard, message building, OAuth state, config validation, Graph calls."""
from __future__ import annotations

import base64
import email
import email.policy
import sys
import time
import types
import uuid
from pathlib import Path

import httpx
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "apps" / "api"))

from joltiq.core.errors import AppError
from joltiq.services import mailbox as mb


def _msg(headers: str) -> email.message.Message:
    return email.message_from_bytes((headers + "\r\n\r\nbody").encode(), policy=email.policy.default)


@pytest.mark.parametrize("headers,auto", [
    ("From: dana@c.test\r\nSubject: help", False),
    ("From: help@acme.test\r\nSubject: loop", True),
    ("From: MAILER-DAEMON@x.test\r\nSubject: bounce", True),
    ("From: a@c.test\r\nAuto-Submitted: auto-replied", True),
    ("From: a@c.test\r\nPrecedence: bulk", True),
    ("From: a@c.test\r\nList-Id: <news.c.test>", True),
    ("From: a@c.test\r\nX-JoltIQ-Sent: 1", True),
])
def test_loop_guard(headers, auto):
    assert mb.is_automated(_msg(headers), "help@acme.test") is auto


def _integ(**cfg):
    return types.SimpleNamespace(id=uuid.uuid4(), org_id=uuid.uuid4(), config=cfg)


def test_build_message_threads_and_marks():
    m = mb.build_message(_integ(address="help@acme.test", display_name="Acme Support"), "dana@c.test", "Re: [#12] Outlook", "Hi", "<abc@x>")
    assert m["In-Reply-To"] == "<abc@x>" and m["X-JoltIQ-Sent"] == "1" and "Acme Support" in m["From"]
    assert m["Message-ID"].endswith("@acme.test>")


def test_oauth_state_roundtrip_tamper_and_expiry(monkeypatch):
    i = _integ(provider="outlook", client_id="cid", ms_tenant="contoso.onmicrosoft.com")
    url = mb.oauth_start(i)
    assert url.startswith("https://login.microsoftonline.com/contoso.onmicrosoft.com/oauth2/v2.0/authorize?")
    import urllib.parse
    state = dict(urllib.parse.parse_qsl(urllib.parse.urlparse(url).query))["state"]
    assert mb.verify_state(state)["i"] == str(i.id)
    with pytest.raises(AppError):
        mb.verify_state(state[:-2] + "00")
    monkeypatch.setattr(time, "time", lambda: 10**10)
    with pytest.raises(AppError):
        mb.verify_state(state)


def test_clean_config():
    cfg, sec = mb.clean_config({"provider": "imap", "preset": "gmail_app_password", "username": "h@a.test", "evil": 1}, "pw")
    assert cfg["imap_host"] == "imap.gmail.com" and "evil" not in cfg and '"pw"' in sec
    with pytest.raises(AppError):
        mb.clean_config({"provider": "gmail"}, "s")  # no client id
    with pytest.raises(AppError):
        mb.clean_config({"provider": "pop3"}, "s")


def test_graph_backend_reads_marks_and_sends(monkeypatch):
    calls = []

    def h(req: httpx.Request) -> httpx.Response:
        calls.append((req.method, req.url.path))
        if req.url.path.endswith("/inbox/messages"):
            return httpx.Response(200, json={"value": [{"id": "AAA"}]})
        if req.url.path.endswith("/$value"):
            return httpx.Response(200, content=b"From: x@c.test\r\nSubject: hi\r\n\r\nbody")
        return httpx.Response(202 if req.url.path.endswith("sendMail") else 200, json={})

    monkeypatch.setitem(mb._TRANSPORT_OVERRIDE, "outlook", httpx.MockTransport(h))
    monkeypatch.setattr(mb, "_access_token", lambda db, integ: "tok")
    b = mb._Api(None, _integ(provider="outlook", address="help@acme.test"))
    got = b.unread()
    assert got[0][0] == "AAA" and got[0][1].startswith(b"From:")
    b.mark_read("AAA")
    b.send(mb.build_message(_integ(address="help@acme.test"), "x@c.test", "Re: hi", "ok"))
    assert ("PATCH", "/v1.0/me/messages/AAA") in calls and ("POST", "/v1.0/me/sendMail") in calls
    assert base64  # used by Graph MIME send
