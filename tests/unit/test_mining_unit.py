"""DB-free checks for past-ticket grouping."""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "apps" / "api"))

from joltiq.services.knowledge.embeddings import local_embed  # noqa: E402
from joltiq.services.knowledge.mining import _split_imported, group  # noqa: E402


def test_split_imported_ticket_text():
    p, r = _split_imported("Problem: Printer offline\n\nIt is offline\n\nResolution: Reinstalled driver\nTags: printer\n")
    assert p.startswith("Printer offline") and r == "Reinstalled driver"
    assert _split_imported("Problem: x\n\nResolution: (not recorded)\n")[1] == ""


def test_grouping_separates_issues_and_keeps_one_offs_alone():
    texts = ["Outlook crashes when opening PDF attachment", "Outlook crash opening PDF attachments",
             "Opening a PDF attachment makes Outlook crash", "Printer offline after Windows update",
             "Printer shows offline after the Windows update", "Need a new monitor for my desk"]
    groups = group([local_embed(t) for t in texts], 0.45)
    sets = [set(g) for g in groups]
    assert {0, 1, 2} in sets and {3, 4} in sets and {5} in sets
