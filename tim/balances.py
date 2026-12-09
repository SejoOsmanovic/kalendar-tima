from collections import Counter
from datetime import date, timedelta

from django.utils import timezone

from .models import AnnualAllowance, Day


def balance_kind(day):
    if day.date.weekday() < 5 and (day.kind == "holiday" or day.is_paid is True):
        return "free" if day.kind == "vacation" else day.kind
    return None


def balances(worker, year, *, days=None):
    """Derive balances from calendar days so undo/delete cannot leave stale totals."""
    allowance = AnnualAllowance.objects.filter(worker=worker, year=year).first()
    categories = {
        "free": {"label": "Days off", "field": "days_off", "used": 0, "reserved": 0},
        "sick": {"label": "Sick days", "field": "sick_days", "used": 0, "reserved": 0},
        "holiday": {"label": "Holidays", "field": "holidays", "used": 0, "reserved": 0},
    }
    today = timezone.localdate()
    if days is None:
        days = Day.objects.filter(worker=worker, date__range=(date(year, 1, 1), date(year, 12, 31)))
    for day in days:
        kind = balance_kind(day)
        if kind in categories:
            categories[kind]["used" if day.date <= today else "reserved"] += 1
    for row in categories.values():
        row["total"] = getattr(allowance, row["field"]) if allowance else None
        row["remaining"] = row["total"] - row["used"] - row["reserved"] if allowance else None
    return list(categories.values())


def personal_pto_remaining(worker):
    remaining = {
        year: {"free": days_off, "sick": sick_days}
        for year, days_off, sick_days in AnnualAllowance.objects.filter(worker=worker)
        .values_list("year", "days_off", "sick_days")
    }
    if remaining:
        paid_days = Day.objects.filter(
            worker=worker, date__year__in=remaining, kind__in=("free", "vacation", "sick"), is_paid=True,
        ).only("date", "kind", "is_paid")
        for day in paid_days:
            kind = balance_kind(day)
            if kind:
                remaining[day.date.year][kind] -= 1
    return remaining


def covers_pto(remaining, kind, start, end=None):
    end = end or start
    dates = (start + timedelta(days=offset) for offset in range((end - start).days + 1))
    weekdays = Counter(day.year for day in dates if day.weekday() < 5)
    return bool(weekdays) and all(remaining.get(year, {}).get(kind, 0) >= days for year, days in weekdays.items())
