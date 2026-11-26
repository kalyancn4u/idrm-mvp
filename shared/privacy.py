"""
Who may see how much of a help request (ADR-0015, the "reveal ladder").

This is the first slice of the privacy design
(docs/design/PRIVACY-FIRST-DATA-DESIGN.md §7), covering PENDING-TASKS
Part G tasks G-1 and G-2 and workflow gap WF3:

* A provider sees a request only if they belong to a VERIFIED organization.
  Anyone may sign up as a provider and is active at once, so membership of a
  verified organization is what makes a provider trusted.
* Such a provider sees an APPROVED request only coarsely: type, urgency,
  status, a location snapped to a ~1 km grid, and a short summary with phone
  numbers, emails and links removed (`public_summary`). Not the full
  description, not the requester id. (ADR-0014: nothing before approval.)
* Once their organization is assigned, they see the request in full, except
  the requester's account id, which providers never need.
* After the request closes, the assigned organization keeps the full view for
  a grace window (default 72 h, ADR-0015 D7), then drops to the coarse view.
* The guest tracking token is never part of a normal view; the API adds it
  only to the response that creates the request.

The numbers (grid size, grace hours) are settings — see
docs/design/DATA-CONFIGURATION.md. The functions take them as arguments, so
this module stays free of configuration and easy to test.

* Who may see the requester's phone (`may_reveal`): the assigned team and
  coordinators by one recorded tap, admins and others only by break-glass
  (D2, D5). Decision only, not yet called: the reveal endpoint needs the
  contact table from G-4.
* The ~5 km grid for rural regions (`coarse_grid`, D3) — also not called
  yet, because regions have no rural marker until G-4.

Not yet here: admins still get the full view in `incident_view` (D5 says
break-glass only; changing it needs the console's review list first).

Pure functions only: no database, no FastAPI, no Flask (CLAUDE.md rule 1),
so the rules can be unit-tested as a table (tests/unit/test_privacy.py).

Used by: app/modules/incidents/router.py. The staff console does not call it
yet — only coordinators and admins can sign in there, and they see every
request in full under these rules too.

Also here: `redact_audit_values`, which keeps personal values out of the
append-only audit log (Part G task G-6; used by shared/audit.py).
"""

from __future__ import annotations

import enum
import math
import re
import uuid
from collections.abc import Collection
from dataclasses import dataclass
from datetime import datetime, timedelta

# Defaults; the running app passes the configured values from shared/config.py.
# 0.01 degree is about 1.1 km north-south (and about 1 km east-west in India).
COARSE_GRID_DEGREES = 0.01
ASSIGNEE_GRACE_HOURS = 72

# A request in one of these states is over; the grace window starts.
CLOSED_STATUSES = frozenset({"completed", "verified", "cancelled", "rejected"})


class View(enum.IntEnum):
    """How much of one request a viewer may see. Higher includes lower."""

    NONE = 0
    COARSE = 1
    FULL = 2


STAFF_ROLES = frozenset({"coordinator", "admin"})


def incident_view(
    *,
    role: str | None,
    viewer_id: uuid.UUID | None,
    status: str,
    requester_id: uuid.UUID | None,
    assigned_organization_id: uuid.UUID | None,
    verified_org_ids: Collection[uuid.UUID] = (),
    closed_at: datetime | None = None,
    now: datetime | None = None,
    grace_hours: int = ASSIGNEE_GRACE_HOURS,
) -> View:
    """Decide the view one viewer gets of one request.

    `status` is the request's status value (e.g. "approved").
    `verified_org_ids` are the VERIFIED organizations the viewer belongs to.
    `closed_at` is when the request entered a closed state; with `now` and
    `grace_hours` it decides whether the assigned organization still gets the
    full view. If either time is missing, the grace window is not applied
    (the safe failure for a rescue in progress is to keep showing it).
    """
    if role in STAFF_ROLES:
        return View.FULL
    if role == "citizen":
        return View.FULL if viewer_id is not None and requester_id == viewer_id else View.NONE
    if role == "provider":
        if not verified_org_ids:
            return View.NONE
        if assigned_organization_id is not None and assigned_organization_id in verified_org_ids:
            if (status in CLOSED_STATUSES and closed_at is not None and now is not None
                    and now - closed_at > timedelta(hours=grace_hours)):
                return View.COARSE          # job over, grace window passed (D7)
            return View.FULL
        if status == "approved":
            return View.COARSE
        return View.NONE
    return View.NONE


def may_see_requester_id(role: str | None) -> bool:
    """Providers never see the requester's account id (it links requests together)."""
    return role in STAFF_ROLES or role == "citizen"


def snap(value: float, step: float = COARSE_GRID_DEGREES) -> float:
    """Round a coordinate to the nearest grid line.

    Deterministic on purpose: random noise could be averaged away by asking
    many times; a snapped value is the same every time.

    The SQL in the nearby search snaps with PostGIS `ST_SnapToGrid` on the
    same grid. The two may differ for a point lying exactly halfway between
    grid lines; that changes which neighbouring point is shown, never the
    precision.
    """
    return round(math.floor(value / step + 0.5) * step, 6)


RURAL_GRID_DEGREES = 0.05


def coarse_grid(region_is_rural: bool | None, *, urban: float = COARSE_GRID_DEGREES,
                rural: float = RURAL_GRID_DEGREES) -> float:
    """The grid to snap a request's location to while providers browse (D3).

    In a village a ~1 km cell may hold one house, so the "rough" location
    would point at the home. Rural regions therefore use a ~5 km cell.
    `None` (the region is not marked either way — every region today, until
    G-4 adds the marker) means urban: the setting most people live under.
    """
    return rural if region_is_rural else urban


# ---- Reveal on request: the phone number (D2, D5; design §7, §8.5, §8.6) ----
#
# Nobody below staff sees the requester's phone just by opening a request.
# The assigned team and coordinators get it by ONE TAP that is recorded
# (who, when, why) — not a barrier, but every disclosure becomes a deliberate
# act that can be answered for later ("who called Meera?") and a stolen
# account cannot harvest numbers in bulk without tripping the hourly limit.
# Admins and others see it only through BREAK-GLASS: a reason from a fixed
# list plus one typed line, reviewed afterwards by another person.
#
# This is the decision only. Writing the `pii_reveals` row, the audit row and
# the 24-hour expiry needs tables from G-4; `POST /incidents/{id}/reveal`
# comes with them.

REVEALABLE_FIELDS = frozenset({"phone"})
BREAK_GLASS_REASONS = frozenset({"life_safety", "cross_region_support", "data_subject_request", "legal"})
REVEAL_LIMIT_PER_HOUR = 20


@dataclass(frozen=True)
class RevealDecision:
    """The answer to "may this viewer see this field now?".

    `reason` is a short code for logs, tests and the error message.
    `record` — write a `pii_reveals` row and an audit row (without the value).
    `break_glass` — allowed only because a break-glass reason was given;
    the event goes on the review list.
    """

    allowed: bool
    reason: str
    record: bool = False
    break_glass: bool = False


def may_reveal(
    *,
    field: str,
    role: str | None,
    viewer_id: uuid.UUID | None,
    status: str,
    requester_id: uuid.UUID | None,
    assigned_organization_id: uuid.UUID | None,
    verified_org_ids: Collection[uuid.UUID] = (),
    closed_at: datetime | None = None,
    now: datetime | None = None,
    grace_hours: int = ASSIGNEE_GRACE_HOURS,
    requester_allows_reveal: bool = True,
    coordinator_own_region: bool = True,
    reveals_in_last_hour: int = 0,
    limit_per_hour: int = REVEAL_LIMIT_PER_HOUR,
    break_glass_reason: str | None = None,
    break_glass_note: str | None = None,
) -> RevealDecision:
    """Decide whether `viewer` may see `field` of one request (design §7 table).

    `requester_allows_reveal` — the requester's choice at submission (§7.2):
    False means "contact me only through the app". It binds everyone; only
    break-glass overrides it. Default True, the design's default, until G-4
    stores the choice.
    `coordinator_own_region` — whether the request is in the coordinator's
    region. Coordinators have no region yet (PENDING-TASKS C-3), so the
    default treats every request as theirs.
    `reveals_in_last_hour` — how many fields this viewer revealed in the last
    hour, counted by the caller; at `limit_per_hour` the answer is no.
    """
    if field not in REVEALABLE_FIELDS:
        return RevealDecision(False, "unknown_field")

    # The requester sees their own details; nothing to reveal or record.
    if role == "citizen" and viewer_id is not None and viewer_id == requester_id:
        return RevealDecision(True, "owner")

    # Who could get it by a tap, before the requester's choice is applied.
    if role == "provider":
        view = incident_view(
            role=role, viewer_id=viewer_id, status=status, requester_id=requester_id,
            assigned_organization_id=assigned_organization_id,
            verified_org_ids=verified_org_ids, closed_at=closed_at, now=now,
            grace_hours=grace_hours,
        )
        by_tap = view == View.FULL     # verified, assigned, within the grace window
        may_break_glass = False        # a provider who is not assigned has no reason to call
    elif role == "coordinator":
        by_tap = coordinator_own_region
        may_break_glass = True
    elif role == "admin":
        by_tap = False                 # D5: admins run the platform, not rescues
        may_break_glass = True
    else:
        return RevealDecision(False, "not_permitted")

    if reveals_in_last_hour >= limit_per_hour:
        return RevealDecision(False, "rate_limited")

    if by_tap and requester_allows_reveal:
        return RevealDecision(True, "one_tap", record=True)

    if not may_break_glass:
        if by_tap:
            return RevealDecision(False, "requester_chose_app_only")
        return RevealDecision(False, "not_assigned")

    if break_glass_reason is None:
        return RevealDecision(False, "needs_break_glass")
    if break_glass_reason not in BREAK_GLASS_REASONS or not (break_glass_note or "").strip():
        return RevealDecision(False, "bad_break_glass")
    return RevealDecision(True, "break_glass", record=True, break_glass=True)


# ---- Audit: record the fact, not the data (G-6, privacy design §8.9) ---------
#
# `audit_logs` can never be changed or deleted (ADR-0003). Anything personal
# written there could therefore never be erased, which breaks the right to
# erasure. So audit rows say WHAT happened to WHICH record; the personal
# values themselves stay in their own tables, where retention can delete them.
#
# Matching is by key name, case-insensitive, at any depth. Deliberately NOT
# listed: `name` — audit rows record organization, unit and policy names, which
# are not personal data. No call site logs a person's name; if one ever needs
# to, log the user id instead.
REDACTED = "[redacted]"

PERSONAL_AUDIT_KEYS = frozenset({
    "email",
    "phone",
    "guest_contact",
    "description",
    "location",
    "latitude",
    "longitude",
    "address",
    "review",
    "password",
    "token",
    "tracking_token",
    "refresh_token",
    "entity_value",
})

# Any key starting with one of these is personal too (e.g. contact_phone,
# contact_name in the planned incident_contacts table).
PERSONAL_AUDIT_PREFIXES = ("contact_",)


def _is_personal_key(key: object, extra_keys: Collection[str] = ()) -> bool:
    k = str(key).lower()
    return (k in PERSONAL_AUDIT_KEYS or k in extra_keys
            or k.startswith(PERSONAL_AUDIT_PREFIXES))


def redact_audit_values(values, extra_keys: Collection[str] = ()):
    """Return a copy of audit `old_values` / `new_values` with personal values masked.

    The key is kept and its value becomes "[redacted]", so the row still shows
    WHICH field was involved. Nested dicts and lists are handled; None stays
    None. The input is never modified.

    `extra_keys` (lower-case) ADDS keys to the built-in list — the operator's
    AUDIT_REDACT_EXTRA_KEYS setting. There is deliberately no way to remove one.

    This is a safety net. Call sites should not pass personal values at all.
    """
    if values is None:
        return None
    if isinstance(values, dict):
        return {k: (REDACTED if _is_personal_key(k, extra_keys) and v is not None
                    else redact_audit_values(v, extra_keys))
                for k, v in values.items()}
    if isinstance(values, list | tuple):
        return [redact_audit_values(v, extra_keys) for v in values]
    return values


# ---- Scrubbed summary for the coarse view (G-5, privacy design §8.4) ---------
#
# People type phone numbers, emails and links into a request's description.
# A provider who is NOT yet assigned sees only a short summary with those
# removed — enough to judge "can my team help?", not enough to contact or
# find the person.
#
# Being honest about the limits: these are patterns, so they miss things —
# names, street addresses, numbers written in Hindi or Telugu words, numbers
# split by words ("98 four 0…"). That is acceptable only because the summary
# goes to providers in VERIFIED organizations, and the full text still waits
# for assignment. Until G-4 stores a summary a coordinator can edit, it is
# computed on the fly from the description.
SUMMARY_MAX_CHARS = 140

_EMAIL = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
_URL = re.compile(r"(?:https?://|www\.)\S+", re.IGNORECASE)
# A run of digits with optional spaces, dots, dashes, slashes or brackets
# between them; it counts as a number to hide when it holds 6 or more digits
# (Indian mobile numbers have 10, landlines 6–8 plus a code, Aadhaar 12, PIN
# codes 6). Short numbers such as "3 people" or "flat 302" are kept.
_DIGIT_RUN = re.compile(r"\+?\d[\d\s().\-/]*\d")
_MIN_DIGITS_TO_HIDE = 6
# Numbers spelled out in English words: five or more in a row is a phone.
_NUMBER_WORDS = r"(?:zero|oh|one|two|three|four|five|six|seven|eight|nine|double|triple)"
_SPELLED = re.compile(rf"\b{_NUMBER_WORDS}(?:[\s,\-]+{_NUMBER_WORDS}){{4,}}\b", re.IGNORECASE)
_SPACES = re.compile(r"\s+")


def _hide_long_digit_runs(match: re.Match) -> str:
    digits = sum(ch.isdigit() for ch in match.group(0))
    return "[number]" if digits >= _MIN_DIGITS_TO_HIDE else match.group(0)


def scrub_text(text: str | None) -> str:
    """Replace emails, links and long numbers in free text with placeholders.

    Order matters: emails and links first (they contain digits and dots that
    the number rule would otherwise cut up), then numbers.
    """
    if not text:
        return ""
    out = _EMAIL.sub("[email]", text)
    out = _URL.sub("[link]", out)
    out = _SPELLED.sub("[number]", out)
    out = _DIGIT_RUN.sub(_hide_long_digit_runs, out)
    return _SPACES.sub(" ", out).strip()


def public_summary(text: str | None, max_chars: int = SUMMARY_MAX_CHARS) -> str:
    """A scrubbed, shortened version of a description for the coarse view.

    Scrubbed BEFORE shortening, so a number cut in half by the length limit
    cannot slip through. Cut at a word boundary and marked with "…".
    """
    clean = scrub_text(text)
    if len(clean) <= max_chars:
        return clean
    cut = clean[: max_chars - 1]
    if " " in cut:
        cut = cut[: cut.rfind(" ")]
    return cut.rstrip(" ,.;:-") + "…"
