"""Parse a traveller's date answer into a concrete calendar date.

Live flight/hotel pricing needs a real departure date and night count, so vague
answers ("mid July", "summer", a "12-16" range) are rejected and re-asked - an
approximate date silently turned into a wrong price is worse than asking again.

Stdlib only: keeps the action-server image dependency-free and easy to test.
"""

import re
from datetime import date
from typing import Optional

_MONTHS = {
    "jan": 1, "january": 1, "feb": 2, "february": 2, "mar": 3, "march": 3,
    "apr": 4, "april": 4, "may": 5, "jun": 6, "june": 6, "jul": 7, "july": 7,
    "aug": 8, "august": 8, "sep": 9, "sept": 9, "september": 9, "oct": 10,
    "october": 10, "nov": 11, "november": 11, "dec": 12, "december": 12,
}

# Words that signal the answer is too vague to pin to a single day.
_VAGUE = re.compile(
    r"\b(mid|early|late|beginning|start|end|sometime|around|about|"
    r"summer|spring|autumn|fall|winter|next|this|coming|week|weekend|ish)\b"
)
# A day range like "12-16" or "12 to 16" - ambiguous for a single date field.
_RANGE = re.compile(r"\d{1,2}\s*(?:[-–-]|to)\s*\d{1,2}")


def _make(year: Optional[int], month: int, day: int, today: date) -> Optional[str]:
    """Build an ISO date, inferring a sensible year and rejecting nonsense."""
    if not (1 <= month <= 12 and 1 <= day <= 31):
        return None
    try:
        if year is None:
            # no year given: assume next occurrence (this year, else next)
            candidate = date(today.year, month, day)
            if candidate < today:
                candidate = date(today.year + 1, month, day)
        else:
            if year < 100:
                year += 2000
            candidate = date(year, month, day)
    except ValueError:
        return None  # e.g. 31 February
    return candidate.isoformat()


def parse_trip_date(text: str, today: Optional[date] = None) -> Optional[str]:
    """Return an ISO 'YYYY-MM-DD' string for a concrete date, or None if the
    input is empty, vague, a range, or otherwise not a single calendar day."""
    if not text:
        return None
    today = today or date.today()
    t = text.strip().lower()

    # 1) ISO  2026-07-15  (parsed before the range check, since '07-15' would
    #    otherwise read as a range).
    m = re.search(r"\b(\d{4})-(\d{1,2})-(\d{1,2})\b", t)
    if m:
        return _make(int(m.group(1)), int(m.group(2)), int(m.group(3)), today)

    # 2) Numeric D/M/Y (European order)  15/07/2026 · 15.07.26 · 15-7-2026
    m = re.search(r"\b(\d{1,2})[/.\-](\d{1,2})[/.\-](\d{2,4})\b", t)
    if m:
        return _make(int(m.group(3)), int(m.group(2)), int(m.group(1)), today)

    # Anything below here is a word-ish date - now reject the vague/range ones.
    if _VAGUE.search(t) or _RANGE.search(t):
        return None

    # 3) "15 July" / "15th of July 2026"
    m = re.search(r"\b(\d{1,2})(?:st|nd|rd|th)?\s+(?:of\s+)?([a-z]+)\.?\s*(\d{4})?\b", t)
    if m and m.group(2) in _MONTHS:
        year = int(m.group(3)) if m.group(3) else None
        return _make(year, _MONTHS[m.group(2)], int(m.group(1)), today)

    # 4) "July 15" / "July 15th 2026"
    m = re.search(r"\b([a-z]+)\.?\s+(\d{1,2})(?:st|nd|rd|th)?\s*(\d{4})?\b", t)
    if m and m.group(1) in _MONTHS:
        year = int(m.group(3)) if m.group(3) else None
        return _make(year, _MONTHS[m.group(1)], int(m.group(2)), today)

    return None


def nights_between(check_in_iso: str, check_out_iso: str) -> Optional[int]:
    """Number of nights between two ISO dates, or None if the order is wrong."""
    try:
        ci = date.fromisoformat(check_in_iso)
        co = date.fromisoformat(check_out_iso)
    except (ValueError, TypeError):
        return None
    delta = (co - ci).days
    return delta if delta >= 1 else None
