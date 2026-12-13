"""Past tickets -> grouped recurring issues -> draft knowledge articles (local fixture AI, no external calls)."""
from __future__ import annotations

import pytest

pytestmark = pytest.mark.mocked

CSV = """id,subject,description,resolution,status
1,Outlook crashes when opening PDF attachment,Outlook closes when I open a PDF attachment,Repaired Office and reset the PDF preview handler,solved
2,Outlook crashes opening PDF attachments,Outlook crashes every time a PDF attachment is opened,Reset the PDF preview handler and repaired Office,solved
3,Outlook crash on PDF attachment,Opening a PDF attachment makes Outlook crash,Repaired Office then reset PDF preview handler,closed
4,Printer offline after Windows update,The office printer shows offline after the Windows update,Reinstalled the printer driver and restarted the spooler,solved
5,Printer shows offline after update,After the Windows update the printer is offline,Restarted the print spooler and reinstalled the driver,solved
6,Printer offline after Windows update again,Printer went offline after Windows update,Reinstalled printer driver; restarted spooler service,closed
7,Need a new monitor,Requesting a second monitor for my desk dana@example.com,Ordered a monitor,solved
8,VPN not connecting,VPN fails to connect,,open
"""


def drain(kinds=None):
    from joltiq.services.jobs import drain as d

    return d(kinds)


def test_drafts_one_article_per_recurring_issue(owner):
    r = owner.post("/api/v1/knowledge/import", files={"file": ("tickets.csv", CSV.encode(), "text/csv")}, data={"kind": "tickets"})
    assert r.status_code == 201, r.text
    assert r.json()["imported"] == 7  # unresolved ticket 8 skipped
    q = owner.post("/api/v1/knowledge/articles/from-past-tickets", json={"min_group": 3})
    assert q.status_code == 202, q.text
    assert q.json()["sources"] == 7
    drain(["knowledge.mine_articles"])
    arts = [a for a in owner.get("/api/v1/knowledge/articles").json()["items"] if a.get("drafted_by_ai")]
    assert len(arts) == 2, [a["title"] for a in arts]  # Outlook/PDF and printer; the one-off monitor request is not an article
    for a in arts:
        assert a["status"] == "draft" and a["executable"] is False and a["verified_resolution"] is False
        detail = owner.get(f"/api/v1/knowledge/articles/{a['id']}").json()
        body = detail["body"]
        assert body["derived_from"] == "past_tickets" and body["occurrences"] == 3 and len(body["mined_from"]) == 3
        assert "example.com" not in str(detail)
    # Running again does not duplicate articles for issues already covered.
    owner.post("/api/v1/knowledge/articles/from-past-tickets", json={"min_group": 3})
    drain(["knowledge.mine_articles"])
    again = [a for a in owner.get("/api/v1/knowledge/articles").json()["items"] if a.get("drafted_by_ai")]
    assert len(again) == 2
    notes = owner.get("/api/v1/notifications").json()["items"]
    assert any("draft article" in n["title"] for n in notes)


def test_not_enough_history(owner):
    r = owner.post("/api/v1/knowledge/articles/from-past-tickets", json={})
    assert r.status_code == 400 and r.json()["error"]["code"] == "not_enough_data"
