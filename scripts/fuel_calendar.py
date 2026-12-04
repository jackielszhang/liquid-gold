"""South African monthly fuel price dates."""

from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo


def today_sast() -> date:
    return datetime.now(ZoneInfo("Africa/Johannesburg")).date()


def first_wednesday(year: int, month: int) -> date:
    first = date(year, month, 1)
    return first + timedelta(days=(2 - first.weekday()) % 7)


def current_adjustment_date(today: date) -> date:
    current = first_wednesday(today.year, today.month)
    if today >= current:
        return current
    previous = today.replace(day=1) - timedelta(days=1)
    return first_wednesday(previous.year, previous.month)


def next_adjustment_date(today: date) -> str:
    current = first_wednesday(today.year, today.month)
    if today < current:
        return current.isoformat()
    following = (today.replace(day=28) + timedelta(days=4)).replace(day=1)
    return first_wednesday(following.year, following.month).isoformat()
