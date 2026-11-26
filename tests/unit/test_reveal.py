"""Phone reveal and the rural grid (ADR-0015 D2, D3, D5) as tables — pure, no database.

Each row reads like the design's §7 table: who asks, in which situation,
and what they get. `reason` codes are what the reveal endpoint will return.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

import pytest

from shared.privacy import coarse_grid, may_reveal

ME = uuid.uuid4()
REQUESTER = uuid.uuid4()
MY_ORG = uuid.uuid4()
OTHER_ORG = uuid.uuid4()
NOW = datetime(2026, 11, 26, 12, 0, tzinfo=UTC)


def ask(role, **kw):
    args = dict(
        field="phone", role=role, viewer_id=ME, status="accepted", requester_id=REQUESTER,
        assigned_organization_id=MY_ORG, verified_org_ids=(MY_ORG,), now=NOW,
    )
    args.update(kw)
    return may_reveal(**args)


GLASS = dict(break_glass_reason="life_safety", break_glass_note="Caller unconscious, need next of kin")


@pytest.mark.parametrize("label, role, kw, allowed, reason, record, glass", [
    # Who gets it by one recorded tap
    ("assigned provider, active job", "provider", {}, True, "one_tap", True, False),
    ("assigned provider, in progress", "provider", {"status": "in_progress"}, True, "one_tap", True, False),
    ("assigned provider, closed 10 h ago (grace)", "provider",
     {"status": "completed", "closed_at": NOW - timedelta(hours=10)}, True, "one_tap", True, False),
    ("coordinator, own region", "coordinator", {"status": "created"}, True, "one_tap", True, False),

    # Who never gets it
    ("assigned provider, closed 80 h ago", "provider",
     {"status": "completed", "closed_at": NOW - timedelta(hours=80)}, False, "not_assigned", False, False),
    ("provider, org not verified", "provider", {"verified_org_ids": ()}, False, "not_assigned", False, False),
    ("provider, another org assigned", "provider",
     {"assigned_organization_id": OTHER_ORG}, False, "not_assigned", False, False),
    ("provider, approved, nobody assigned", "provider",
     {"status": "approved", "assigned_organization_id": None}, False, "not_assigned", False, False),
    ("provider cannot break glass", "provider",
     {"assigned_organization_id": OTHER_ORG, **GLASS}, False, "not_assigned", False, False),
    ("another citizen", "citizen", {}, False, "not_permitted", False, False),
    ("not signed in", None, {"viewer_id": None}, False, "not_permitted", False, False),
    ("unknown role", "volunteer", {}, False, "not_permitted", False, False),
    ("unknown field", "coordinator", {"field": "aadhaar"}, False, "unknown_field", False, False),

    # The requester's own details: nothing to reveal or record
    ("the requester", "citizen", {"viewer_id": REQUESTER}, True, "owner", False, False),

    # "Contact me only through the app" (design §7.2)
    ("assigned provider, requester said app only", "provider",
     {"requester_allows_reveal": False}, False, "requester_chose_app_only", False, False),
    ("coordinator, requester said app only", "coordinator",
     {"requester_allows_reveal": False}, False, "needs_break_glass", False, False),
    ("coordinator, app only, break-glass", "coordinator",
     {"requester_allows_reveal": False, **GLASS}, True, "break_glass", True, True),

    # Break-glass: admins (D5) and coordinators outside their region
    ("admin, no reason", "admin", {}, False, "needs_break_glass", False, False),
    ("admin, reason and note", "admin", GLASS, True, "break_glass", True, True),
    ("admin, reason not on the list", "admin",
     {"break_glass_reason": "curious", "break_glass_note": "x"}, False, "bad_break_glass", False, False),
    ("admin, blank note", "admin",
     {"break_glass_reason": "legal", "break_glass_note": "   "}, False, "bad_break_glass", False, False),
    ("coordinator, other region, no reason", "coordinator",
     {"coordinator_own_region": False}, False, "needs_break_glass", False, False),
    ("coordinator, other region, break-glass", "coordinator",
     {"coordinator_own_region": False, "break_glass_reason": "cross_region_support",
      "break_glass_note": "Helping the Chennai desk tonight"}, True, "break_glass", True, True),

    # The hourly limit stops bulk harvesting — break-glass included
    ("coordinator, 19 this hour", "coordinator", {"reveals_in_last_hour": 19}, True, "one_tap", True, False),
    ("coordinator, 20 this hour", "coordinator", {"reveals_in_last_hour": 20}, False, "rate_limited", False, False),
    ("admin break-glass, over the limit", "admin",
     {"reveals_in_last_hour": 25, **GLASS}, False, "rate_limited", False, False),
    ("custom limit 5", "provider", {"reveals_in_last_hour": 5, "limit_per_hour": 5},
     False, "rate_limited", False, False),
])
def test_reveal_table(label, role, kw, allowed, reason, record, glass):
    d = ask(role, **kw)
    assert (d.allowed, d.reason, d.record, d.break_glass) == (allowed, reason, record, glass), label


def test_a_refusal_is_never_recorded_and_never_break_glass():
    for role in ("provider", "coordinator", "admin", "citizen", None):
        for kw in ({}, {"reveals_in_last_hour": 99}, {"field": "x"}, {"assigned_organization_id": None}):
            d = ask(role, **kw)
            if not d.allowed:
                assert not d.record and not d.break_glass


@pytest.mark.parametrize("rural, expected", [(None, 0.01), (False, 0.01), (True, 0.05)])
def test_coarse_grid_defaults(rural, expected):
    assert coarse_grid(rural) == expected


def test_coarse_grid_uses_configured_values():
    assert coarse_grid(True, urban=0.02, rural=0.1) == 0.1
    assert coarse_grid(None, urban=0.02, rural=0.1) == 0.02
