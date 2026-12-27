"""Configuration + term helpers for Testownik Wrapped.

The season window and labels are derived from `users.Term` (never hardcoded).

Which term is the current Wrapped, when it opens and whether it is live are
constance settings, so they can be changed without a deploy. Earlier terms are
the archive and stay available.
"""

from __future__ import annotations

import re
from datetime import date
from enum import StrEnum

from constance import config as constance_config
from django.utils import timezone

from users.models import Term

# --- Scoring ----------------------------------------------------------------

# Composite "wytrwałość" score weights. Must sum to 1.0.
COMPOSITE_WEIGHTS = {
    "study": 0.5,
    "answers": 0.3,
    "active_days": 0.2,
}

TOP_QUIZZES_LIMIT = 5

# With fewer people, creator impact would describe the activity of individuals.
MIN_CREATOR_PEOPLE = 5

# --- Terms ------------------------------------------------------------------

# Real academic term ids look like "2024/25-Z", "2024/25-L" or "2024/25".
# Bookkeeping terms (WINDYKACJA, BO-JSOS, …) don't match and are ignored.
REAL_TERM_ID = re.compile(r"^(\d{4})/\d{2}(?:-([ZL]))?$")

_PL_MONTHS = [
    "sty",
    "lut",
    "mar",
    "kwi",
    "maj",
    "cze",
    "lip",
    "sie",
    "wrz",
    "paź",
    "lis",
    "gru",
]


def is_real_term(term_id: str) -> bool:
    return bool(REAL_TERM_ID.match(term_id or ""))


class Availability(StrEnum):
    OPEN = "open"
    NOT_OPEN = "not_open"
    DISABLED = "disabled"


def _term_order(term_id: str) -> tuple[int, int]:
    """Chronological key. The winter semester (Z) comes before the summer one (L)."""
    match = REAL_TERM_ID.match(term_id)
    if match is None:
        raise ValueError(f"Not an academic term id: {term_id!r}")
    return int(match[1]), {"Z": 0, "L": 1, None: 2}[match[2]]


def availability(term_id: str) -> Availability:
    """Whether reports for a real term may be shown now."""
    order = _term_order(term_id)
    current = _term_order(constance_config.WRAPPED_CURRENT_TERM)
    if order < current:
        return Availability.OPEN
    if order > current or timezone.localdate() < constance_config.WRAPPED_OPENS_AT:
        return Availability.NOT_OPEN
    return Availability.OPEN if constance_config.WRAPPED_ENABLED else Availability.DISABLED


def real_terms():
    """All eligible terms (real id, has start + finish), newest first."""
    terms = [t for t in Term.objects.all() if is_real_term(t.id) and t.start_date and t.finish_date]
    return sorted(terms, key=lambda t: t.finish_date, reverse=True)


def _is_semester(term: Term) -> bool:
    return "-" in term.id  # e.g. 2024/25-Z vs the whole-year 2024/25


def started_semesters() -> list[Term]:
    """Semesters that there can be reports for, newest first."""
    today = timezone.localdate()
    return [t for t in real_terms() if _is_semester(t) and t.start_date <= today]


def select_term(term_id: str | None = None) -> Term | None:
    """Resolve the term to generate for.

    With `term_id`, returns that term (if real). Otherwise the current semester
    (today within [start, finish]), preferring semester terms over the
    whole-year term, and falling back to the most recent semester.
    """
    terms = real_terms()
    if term_id is not None:
        return next((t for t in terms if t.id == term_id), None)

    today = date.today()
    current = [t for t in terms if t.start_date <= today <= t.finish_date]
    semesters_current = [t for t in current if _is_semester(t)]
    pool = semesters_current or current
    if pool:
        return max(pool, key=lambda t: t.finish_date)

    semesters = [t for t in terms if _is_semester(t)]
    return (semesters or terms)[0] if terms else None


def year_label(term: Term) -> str:
    """'2024/25-Z' → '24/25'."""
    base = term.id.split("-")[0]
    if "/" in base:
        left, right = base.split("/", 1)
        return f"{left[-2:]}/{right[-2:]}"
    return term.id


def _pl_date(value: date) -> str:
    return f"{value.day} {_PL_MONTHS[value.month - 1]}"


def date_range_label(term: Term, upper_bound: date | None = None) -> str:
    """'1 paź — 28 lut' from the term's start date to the visible end date."""
    end_date = term.finish_date
    if upper_bound is not None:
        end_date = min(term.finish_date, upper_bound)
        end_date = max(term.start_date, end_date)
    return f"{_pl_date(term.start_date)} — {_pl_date(end_date)}"


def season_block(term: Term, upper_bound: date | None = None) -> dict[str, str]:
    """The `season` block of the payload, derived from the term."""
    return {
        "label": term.name or term.id,
        "date_range": date_range_label(term, upper_bound),
        "year_label": year_label(term),
    }
