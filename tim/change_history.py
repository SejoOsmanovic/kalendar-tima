from collections import defaultdict
from datetime import date

from .models import AdminChange

PAY_LABELS = {True: "PTO (paid)", False: "Unpaid", None: "Not specified"}
DATE_FIELDS = {"Date", "Through"}
FIELD_ORDER = ("Date", "Through", "Holiday name", "Team members", "Pay status", "Days off", "Sick days", "Holidays")


def member_label(user):
    full_name = user.get_full_name()
    return f"{full_name} ({user.username})" if full_name else user.username


def record_change(actor, action, subject, *, before=None, after=None):
    before, after = before or {}, after or {}
    if before != after:
        AdminChange.objects.create(
            actor_name=member_label(actor), action=action, subject=subject,
            before=before, after=after,
        )


def calendar_values(start, end, assignments, *, holiday_name=None):
    values = {"Date": start.isoformat()}
    if end != start:
        values["Through"] = end.isoformat()
    if holiday_name is not None:
        values["Holiday name"] = holiday_name

    members = []
    pay_groups = defaultdict(list)
    for worker, paid in sorted(assignments, key=lambda assignment: assignment[0].pk):
        label = member_label(worker)
        members.append(label)
        pay_groups[paid].append(label)
    values["Team members"] = ", ".join(members)
    if len(pay_groups) == 1:
        values["Pay status"] = PAY_LABELS[next(iter(pay_groups))]
    elif pay_groups:
        values["Pay status"] = "\n".join(
            f"{label} · {', '.join(pay_groups[status])}" for status, label in PAY_LABELS.items() if status in pay_groups
        )
    return values


def approved_leave_values(item):
    values = calendar_values(item.start, item.end, [(item.worker, item.is_paid)])
    if item.is_paid is None and item.day_set.filter(is_paid__isnull=False).exists():
        values["Pay status"] = "Varies by day"
    return values


def display_fields(change):
    labels = set(change.before) | set(change.after)
    ordered = sorted(labels, key=lambda label: (FIELD_ORDER.index(label) if label in FIELD_ORDER else len(FIELD_ORDER), label))
    for label in ordered:
        before, after = change.before.get(label), change.after.get(label)
        is_date = label in DATE_FIELDS
        if is_date:
            before = date.fromisoformat(before) if before else None
            after = date.fromisoformat(after) if after else None
        yield {"label": label, "before": before, "after": after, "is_date": is_date, "changed": before != after}
