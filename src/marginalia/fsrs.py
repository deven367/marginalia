"""Deterministic FSRS-style scheduling for active-defense reviews."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from enum import IntEnum


class Rating(IntEnum):
    AGAIN = 1
    HARD = 2
    GOOD = 3
    EASY = 4


_RELEARN_DAYS = 10 / 1440
_INITIAL_INTERVALS = {
    Rating.AGAIN: _RELEARN_DAYS, Rating.HARD: 1.0, Rating.GOOD: 3.0, Rating.EASY: 7.0,
}
_DIFFICULTY_CHANGE = {
    Rating.AGAIN: 1.25, Rating.HARD: 0.45, Rating.GOOD: -0.15, Rating.EASY: -0.85,
}
_MULTIPLIER_BASE = {Rating.HARD: 1.2, Rating.GOOD: 1.8, Rating.EASY: 2.5}
_MULTIPLIER_GAIN = {Rating.HARD: 0.2, Rating.GOOD: 0.6, Rating.EASY: 1.0}
_DELAY_BOOST = {Rating.HARD: 1.5, Rating.GOOD: 2.0, Rating.EASY: 2.5}
_MAX_INTERVAL_DAYS = 3650


def schedule_card(card: Mapping | None, rating: int, now: datetime) -> dict:
    """Schedule a rating using elapsed time, prior stability, and difficulty."""
    if isinstance(rating, bool) or not isinstance(rating, int):
        raise ValueError("Rating must be an integer from 1 to 4.")
    grade = Rating(rating)
    local_now = now if now.tzinfo else now.replace(tzinfo=UTC)
    utc_now = local_now.astimezone(UTC)
    card = card or {}
    reps = card.get("reps", 0)
    lapses = card.get("lapses", 0)
    previous_difficulty = card.get("difficulty", 5.0)
    # Pull difficulty gently toward the starting value on every review.
    difficulty = min(10.0, max(1.0, 0.95 * previous_difficulty + 0.25 + _DIFFICULTY_CHANGE[grade]))
    if reps == 0:
        scheduled_days = stability = _INITIAL_INTERVALS[grade]
    else:
        stability = max(_RELEARN_DAYS, card["stability"])
        last_stamp = card.get("last_reviewed_at")
        last_review = datetime.fromisoformat(last_stamp) if last_stamp else utc_now
        if last_review.tzinfo is None:
            last_review = last_review.replace(tzinfo=UTC)
        elapsed_days = max(0.0, (utc_now - last_review).total_seconds() / 86400)
        retrievability = (1 + elapsed_days / (9 * stability)) ** -1
        if grade == Rating.AGAIN:
            lapses += 1
            # Retain proportional stability on lapse while scheduling a short relearn step.
            retained = 0.20 + 0.25 * (1.0 - retrievability)
            stability = max(_RELEARN_DAYS, stability * retained)
            scheduled_days = _RELEARN_DAYS
        else:
            # Multiplicative growth: easier cards and delayed recalls grow faster.
            ease = (11.0 - difficulty) / 10.0
            delay_factor = 1.0 + _DELAY_BOOST[grade] * (1.0 - retrievability)
            multiplier = _MULTIPLIER_BASE[grade] + _MULTIPLIER_GAIN[grade] * ease * delay_factor
            base = max(1.0, stability)
            stability = min(float(_MAX_INTERVAL_DAYS), max(base + 1.0, base * multiplier))
            scheduled_days = float(round(stability))
    if scheduled_days < 1.0:
        due_at = (utc_now + timedelta(days=scheduled_days)).isoformat()
    else:
        # Day-or-longer intervals become due at the start of the target local day.
        target_day = (local_now + timedelta(days=int(scheduled_days))).replace(
            hour=0, minute=0, second=0, microsecond=0,
        )
        due_at = target_day.astimezone(UTC).isoformat()
    return {
        "stability": stability,
        "difficulty": difficulty,
        "reps": reps + 1,
        "lapses": lapses,
        "scheduled_days": scheduled_days,
        "due_at": due_at,
        "last_reviewed_at": utc_now.isoformat(),
        "status": "archived" if card.get("status") == "archived" else "review",
    }


def preview_intervals(card: Mapping | None, now: datetime) -> dict[int, str]:
    previews = {}
    for rating in Rating:
        days = schedule_card(card, rating, now)["scheduled_days"]
        if days < 1:
            label = f"{round(days * 1440)}m"
        elif days < 14:
            label = f"{int(days)}d"
        elif days < 60:
            label = f"{round(days / 7)}w"
        elif days < 365:
            label = f"{round(days / 30)}mo"
        else:
            label = f"{round(days / 365)}y"
        previews[int(rating)] = label
    return previews
