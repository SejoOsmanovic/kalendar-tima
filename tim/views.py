from calendar import Calendar
from collections import defaultdict
from datetime import date, timedelta
from functools import wraps

from django.contrib import messages
from django.conf import settings
from django.contrib.auth.decorators import login_required
from django.contrib.auth.models import User
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.paginator import Paginator
from django.db import IntegrityError, transaction
from django.db.models import Count, Exists, OuterRef, Q
from django.http import HttpResponseBadRequest, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.crypto import salted_hmac
from django.views.decorators.http import require_http_methods, require_POST, require_safe

from .forms import AppearanceSettings, Ask, CalendarEntryEdit, Entry, Member, Registration, RoleSelection, ApprovalScope, DateSettings
from .models import Day, KINDS, LEAVE, LeaveRequest, PendingRegistration, JobRole, MemberRole, EntryType, DatePreference
from .models import AdminChange, AnnualAllowance, EntryKindColor, SlackRequestNotice, is_sick_day_name
from .forms import AllowanceSettings
from .balances import balances, covers_pto, personal_pto_remaining
from .change_history import approved_leave_values, calendar_values, display_fields, record_change
from .entry_colors import builtin_entry_labels, day_badge, day_label, entry_kind_names, entry_name_taken, leave_label, lock_entry_labels
from .slack_reminders import active_slack_subscriptions, main_admin_reminder_target, next_workday, queue_request_notices, send_test_reminder

MONTHS = "January February March April May June July August September October November December".split()
ALLOWANCE_FIELDS = ("days_off", "sick_days", "holidays")


def reviewable_requests(user):
    if user.is_staff:
        return LeaveRequest.objects.filter(Q(slack_test_started_by__isnull=True) | Q(slack_test_started_by=user))
    if not user.approval_roles.exists():
        return None
    return LeaveRequest.objects.filter(worker__job__role__approvers=user, slack_test_started_by__isnull=True).exclude(worker=user)


def member_requests(user):
    return LeaveRequest.objects.filter(worker=user, slack_test_started_by__isnull=True)


def labeled_requests(queryset, names=None):
    items = list(queryset.annotate(
        has_individual_pay=Exists(Day.objects.filter(source_id=OuterRef("pk"), is_paid__isnull=False)),
        scheduled_day_count=Count("day"),
    ))
    if items:
        names = names if names is not None else entry_kind_names()
        for item in items:
            item.display_label = leave_label(item, names)
        adjusted = [item for item in items if item.status == "approved" and not item.slack_test_started_by_id
                    and item.scheduled_day_count < (item.end - item.start).days + 1]
        if adjusted:
            scheduled = defaultdict(set)
            for request_id, day in Day.objects.filter(source__in=adjusted).values_list("source_id", "date"):
                scheduled[request_id].add(day)
            for item in adjusted:
                requested = (item.start + timedelta(days=offset) for offset in range((item.end - item.start).days + 1))
                item.removed_dates = [day for day in requested if day not in scheduled[item.pk]]
    return items


def date_style(user):
    return getattr(getattr(user, "date_preference", None), "style", "us")


@login_required
def preferences(request):
    form = DateSettings(request.POST if request.method == "POST" else None, initial={"style": date_style(request.user)})
    if request.method == "POST" and form.is_valid():
        DatePreference.objects.update_or_create(user=request.user, defaults={"style": form.cleaned_data["style"]})
        messages.success(request, "Your date format has been saved.")
        return redirect("calendar")
    return render(request, "preferences.html", {
        "form": form,
        "slack_available": bool(settings.SLACK_BOT_TOKEN and settings.SLACK_REMINDER_KEY),
    })


def badge(request):
    if not request.user.is_authenticated:
        return {"google_client_id": settings.GOOGLE_CLIENT_ID,
                "google_return_url": request.build_absolute_uri(reverse("google_return")) if settings.GOOGLE_REDIRECT_ENABLED else ""}
    decisions = member_requests(request.user).filter(decision_seen=False, status__in=["approved", "rejected"]).order_by("-decided")
    context = {"date_format": "d.m.Y." if date_style(request.user) == "eu" else "m/d/Y",
               "decisions": labeled_requests(decisions)}
    requests = reviewable_requests(request.user)
    if requests is not None:
        context["can_review"] = True
        context["pending"] = requests.filter(status="pending").count()
    if request.user.is_staff:
        context["pending_registrations"] = PendingRegistration.objects.count()
    return context


@login_required
@require_POST
def acknowledge(request, pk):
    member_requests(request.user).filter(pk=pk, status__in=["approved", "rejected"]).update(decision_seen=True)
    return redirect("mine")


def admin(view):
    @login_required
    @wraps(view)
    def guarded(request, *args, **kwargs):
        if not request.user.is_staff:
            raise PermissionDenied
        return view(request, *args, **kwargs)
    return guarded


def name(user):
    return user.get_full_name() or user.username


@admin
@require_safe
def change_history(request):
    page = Paginator(AdminChange.objects.all(), 25).get_page(request.GET.get("page"))
    for change in page:
        change.display_fields = list(display_fields(change))
    return render(request, "change_history.html", {"page": page})


@admin
@require_safe
def admin_settings(request):
    roles = JobRole.objects.annotate(
        has_members=Exists(MemberRole.objects.filter(role_id=OuterRef("pk"))),
        has_approvers=Exists(JobRole.approvers.through.objects.filter(jobrole_id=OuterRef("pk"))),
    )
    entry_types = list(EntryType.objects.annotate(in_use=Exists(Day.objects.filter(entry_type_id=OuterRef("pk")))))
    color_labels = [
        {
            **label,
            "url": reverse("builtin_type_color", args=[kind]),
            "availability_url": reverse("builtin_label_availability", args=[kind]),
        }
        for kind, label in builtin_entry_labels(entry_types).items()
    ]
    color_labels += [
        {
            "name": item.name, "badge_class": item.badge_class, "color": item.color,
            "archived": item.archived, "can_delete": not item.in_use,
            "url": reverse("type_color", args=[item.pk]),
            "availability_url": reverse("entry_type_availability", args=[item.pk]),
        }
        for item in entry_types if not is_sick_day_name(item.name)
    ]
    return render(request, "admin_settings.html", {
        "roles": roles, "colors": JobRole.COLORS, "color_labels": color_labels,
    })


def entry_version(day):
    snapshot = (day.pk, day.date, day.kind, day.is_paid, day.source_id)
    if day.source_id:
        snapshot += (day.source.revision,)
    return salted_hmac("tracker-entry-edit", repr(snapshot), algorithm="sha256").hexdigest()


def holiday_version(entries):
    snapshot = [(entry.pk, entry.worker_id, entry.date.isoformat(), entry.holiday_name, entry.is_paid) for entry in entries]
    return salted_hmac("tracker-holiday-edit", repr(snapshot), algorithm="sha256").hexdigest()


def balance_return_url(request, day):
    origin = request.GET.get("from")
    if origin not in ("my_balance", "member_balance"):
        return None
    year = request.GET.get("year", "")
    if not (len(year) == 4 and year.isascii() and year.isdecimal() and 2000 <= int(year) <= 9998):
        year = day.date.year
    query = {"year": year}
    if origin == "my_balance" and day.worker_id == request.user.pk:
        return reverse("my_balance", query=query, fragment="scheduled-days")
    return reverse("member_balance", args=[day.worker_id], query=query, fragment="scheduled-days")


@login_required
def leave_balance(request, pk=None):
    member = get_object_or_404(User, pk=pk or request.user.pk)
    if member.pk != request.user.pk and not request.user.is_staff:
        if not JobRole.objects.filter(approvers=request.user, memberrole__user=member).exists():
            raise PermissionDenied
    try:
        year = int(request.GET.get("year", timezone.localdate().year))
        if not 2000 <= year <= 9998:
            raise ValueError
    except (TypeError, ValueError):
        return HttpResponseBadRequest("Invalid year.")
    allowance = AnnualAllowance.objects.filter(worker=member, year=year).first()
    initial = {"year": year}
    if allowance:
        initial.update({key: getattr(allowance, key) for key in ALLOWANCE_FIELDS})
    submitted = None
    if request.method == "POST":
        if not request.user.is_staff:
            raise PermissionDenied
        category = request.POST.get("category")
        if category is not None and category not in ALLOWANCE_FIELDS:
            return HttpResponseBadRequest("Choose a valid allowance category.")
        submitted = AllowanceSettings(request.POST, category=category)
        if submitted.is_valid():
            data = submitted.cleaned_data.copy()
            saved_year = data.pop("year")
            with transaction.atomic():
                User.objects.select_for_update().get(pk=member.pk)
                previous = AnnualAllowance.objects.filter(worker=member, year=saved_year).first()
                saved, _ = AnnualAllowance.objects.update_or_create(worker=member, year=saved_year, defaults=data)
                labels = {key: AllowanceSettings.base_fields[key].label for key in ALLOWANCE_FIELDS}
                record_change(request.user, "Annual allowance", f"{name(member)} · {saved_year}",
                              before={label: getattr(previous, key) for key, label in labels.items()} if previous else None,
                              after={label: getattr(saved, key) for key, label in labels.items()})
            messages.success(request, "Annual allowance saved.")
            return redirect(reverse("member_balance", args=[member.pk], query={"year": saved_year}))

    history = list(Day.objects.filter(
        worker=member, date__year=year, kind__in=["free", "vacation", "sick", "holiday"],
    ).select_related("entry_type", "source").order_by("date"))
    balance_rows = balances(member, year, days=history)
    if request.user.is_staff:
        current = AllowanceSettings(initial=initial)
        for row in balance_rows:
            category = row["field"]
            form = submitted if submitted is not None and category in submitted.fields else current
            row["allowance_input"] = form[category]
        source_ids = {day.source_id for day in history if day.source_id}
        last_day_sources = set(Day.objects.filter(source_id__in=source_ids).order_by().values("source_id")
                               .annotate(day_count=Count("pk")).filter(day_count=1).values_list("source_id", flat=True))
        query = {"from": "my_balance" if pk is None else "member_balance", "year": year}
        for day in history:
            if day.kind == "holiday" and not day.source_id:
                day.delete_url = reverse("edit_holiday", args=[day.pk], query={**query, "member": 1})
                day.delete_version = holiday_version([day])
            else:
                day.delete_url = reverse("edit_entry", args=[day.pk], query=query)
                day.delete_version = entry_version(day)
            day.last_scheduled_day = day.source_id in last_day_sources
    builtin_labels = builtin_entry_labels(EntryType.objects.all())
    names = {kind: label["name"] for kind, label in builtin_labels.items()}
    allowance_kinds = {"days_off": "free", "sick_days": "sick", "holidays": "holiday"}
    defaults = dict(KINDS)
    for row in balance_rows:
        kind = allowance_kinds[row["field"]]
        if names[kind] != defaults[kind]:
            row["label"] = names[kind]
    for day in history:
        day.calendar_badge = day_badge(day, builtin_labels)
        day.display_label = day_label(day, names)
    today = timezone.localdate()
    workdays = [day.date for day in history if day.date.weekday() < 5]
    used_days = sum(day <= today for day in workdays)
    return render(request, "balance.html", {"member": member, "year": year, "form": submitted,
        "balance_rows": balance_rows, "history": history, "used_days": used_days,
        "reserved_days": len(workdays) - used_days, "total_days": len(workdays)})


@login_required
def calendar_view(request):
    today = timezone.localdate()
    try:
        selected = date.fromisoformat(request.GET.get("dan", today.isoformat()))
        if not 2 <= selected.year <= 9998:
            raise ValueError
        person = int(request.GET.get("osoba") or 0)
        role = int(request.GET.get("rola") or 0)
    except (ValueError, OverflowError):
        return HttpResponseBadRequest("Invalid date or filter.")
    entry_types = list(EntryType.objects.all())
    builtin_labels = builtin_entry_labels(entry_types)
    names = {kind: label["name"] for kind, label in builtin_labels.items()}
    dates = list(Calendar().itermonthdates(selected.year, selected.month))
    week_start = today - timedelta(days=today.weekday())
    week_end = week_start + timedelta(days=6)
    rows = Day.objects.filter(
        Q(date__range=(dates[0], dates[-1])) | Q(date__range=(week_start, week_end)),
    ).select_related("worker__job__role", "entry_type").order_by("worker__first_name", "worker__username")
    if person:
        rows = rows.filter(worker_id=person)
    if role:
        rows = rows.filter(worker__job__role_id=role)
    days = defaultdict(list)
    for row in rows:
        row.calendar_badge = day_badge(row, builtin_labels)
        row.display_label = day_label(row, names)
        days[row.date].append(row)

    week_absences = {}
    holiday_counts = defaultdict(int)
    for offset in range(7):
        day = week_start + timedelta(days=offset)
        absences = []
        for row in days[day]:
            if row.kind == "holiday":
                holiday_counts[day, row.holiday_name] += 1
            elif day >= today:
                absences.append(row)
        if absences:
            week_absences[day] = absences
    week_holidays = [(day, title or names["holiday"], count) for (day, title), count in sorted(holiday_counts.items())]

    cells = []
    for day in dates:
        day_rows = days[day]
        kinds = set()
        for row in day_rows:
            show_pto = row.is_paid is True and (request.user.is_staff or row.worker_id == request.user.pk)
            kinds.add((row.calendar_badge, row.display_label, show_pto))
        cells.append({"date": day, "kinds": sorted(kinds), "away_count": len(day_rows), "rows": day_rows})
    custom_types = [entry_type for entry_type in entry_types
                    if not entry_type.archived and not is_sick_day_name(entry_type.name)]
    active_labels = {kind: label for kind, label in builtin_labels.items() if not label["archived"]}
    legend = [(label["badge_class"], label["name"]) for label in active_labels.values()]
    legend += [(entry_type.badge_class, entry_type.name) for entry_type in custom_types]
    request_kinds = [(kind, names[kind]) for kind, _ in LEAVE if kind in active_labels]
    entry_shortcuts = []
    query = {"datum": selected.isoformat()}
    entry_kinds = [(kind, names[kind]) for kind in active_labels]
    entry_kinds += [(f"custom-{entry_type.pk}", entry_type.name) for entry_type in custom_types]
    if request.user.is_staff:
        query["osoba"] = person
        entry_shortcuts = [(label, reverse("entry", query={**query, "vrsta": kind})) for kind, label in (
            ("sick", f"Add {names['sick']}"), ("holiday", f"Add {names['holiday']}"),
        ) if kind in active_labels]
        if entry_kinds:
            entry_shortcuts.append(("Other entry", reverse("entry", query={**query, "vrsta": entry_kinds[0][0]})))
    quick_kinds = entry_kinds if request.user.is_staff else request_kinds
    entry_route = "entry" if request.user.is_staff else "ask"
    quick_entry_options = [(label, reverse(entry_route, query={**query, "vrsta": kind})) for kind, label in quick_kinds]
    first = selected.replace(day=1)
    return render(request, "calendar.html", {"selected": selected, "today": today, "month": MONTHS[selected.month-1],
        "prev": (first-timedelta(days=1)).replace(day=1), "next": (first+timedelta(days=32)).replace(day=1),
        "people": User.objects.filter(pending_registration__isnull=True).order_by("first_name","username"), "person": person, "cells": cells,
        "roles": JobRole.objects.all(), "role": role, "rows": days[selected],
        "week_start": week_start, "week_end": week_end, "today_absences": week_absences.pop(today, []),
        "upcoming_absences": week_absences.items(), "week_holidays": week_holidays,
        "holiday_badge": builtin_labels["holiday"]["badge_class"],
        "legend": legend, "entry_shortcuts": entry_shortcuts, "quick_entry_options": quick_entry_options,
        "can_add_entry": bool(entry_kinds), "can_request_leave": bool(request_kinds)})


def insert_days(workers, start, end, kind, source=None, holiday_name="", entry_type_id=None, *, is_paid):
    Day.objects.bulk_create([Day(worker=w, date=start+timedelta(days=i), kind=kind, source=source, holiday_name=holiday_name, entry_type_id=entry_type_id, is_paid=is_paid)
        for w in workers for i in range((end-start).days+1)], batch_size=1000)


@login_required
@transaction.atomic
def ask(request):
    if request.method == "POST":
        lock_entry_labels()
    initial = {"start": request.GET.get("datum", ""), "kind": request.GET.get("vrsta", "free")}
    style = date_style(request.user)
    form = Ask(request.POST if request.method == "POST" else None, date_style=style, initial=initial)
    if request.method == "POST" and form.is_valid():
        data = form.cleaned_data
        message = "Your request has been submitted."
        if data["requested_pto"] and not covers_pto(
            personal_pto_remaining(request.user), data["kind"], data["start"], data["end"],
        ):
            data["requested_pto"] = False
            message = "Your request was submitted without PTO because PTO is unavailable for the selected dates."
        item = LeaveRequest.objects.create(worker=request.user, **data)
        queue_request_notices(item, request.build_absolute_uri("/"))
        messages.success(request, message)
        return redirect("mine")
    year = timezone.localdate().year
    remaining = personal_pto_remaining(request.user)
    if not form.is_bound:
        form.set_pto_default(remaining, year)
    return render(request, "form.html", {
        "form": form, "title": "Request time off", "button": "Submit request",
        "pto_balances": {"year": year, "remaining": remaining, "dateStyle": style},
        "empty_message": "" if form.fields["kind"].choices else "No leave types are available to request.",
    })


@admin
@require_POST
def type_color(request, pk=None, kind=None):
    form = AppearanceSettings(request.POST)
    if not form.is_valid():
        return HttpResponseBadRequest("Choose a valid name and color.")
    if pk is None and kind not in dict(KINDS):
        return HttpResponseBadRequest("Choose a valid entry type.")
    color = form.cleaned_data["color"]
    try:
        with transaction.atomic():
            lock_entry_labels()
            entry_type = get_object_or_404(EntryType, pk=pk) if pk is not None else None
            if entry_type and is_sick_day_name(entry_type.name):
                kind = "sick"
            current = builtin_entry_labels(EntryType.objects.all())[kind] if kind else None
            previous_name = current["name"] if current else entry_type.name
            label = form.cleaned_data["name"] or previous_name
            if label != previous_name and entry_name_taken(label, own_kind=kind, own_type=pk):
                raise ValidationError("An entry type with this name already exists.")
            if kind:
                defaults = {"label": "" if label == dict(KINDS)[kind] else label}
                if color != current["color"]:
                    defaults["color"] = color
                EntryKindColor.objects.update_or_create(kind=kind, defaults=defaults)
            if entry_type:
                # Retain the legacy Sick Day record so existing entries still use the built-in category.
                if kind is None:
                    entry_type.name = label
                entry_type.color = color
                entry_type.save(update_fields=["name", "color"])
    except (IntegrityError, ValidationError):
        messages.error(request, "An entry type with this name already exists.")
    else:
        messages.success(request, f"Changes saved for {label}.")
    return redirect(reverse("admin_settings", query={"panel": "entry-colors"}, fragment="calendar-labels"))


@admin
@require_POST
def change_entry_availability(request, pk=None, kind=None):
    action = request.POST.get("action")
    if action not in {"delete", "archive", "restore"} or (pk is None and kind not in dict(KINDS)):
        return HttpResponseBadRequest("Choose a valid label action.")

    settings_url = reverse("admin_settings", query={"panel": "entry-colors"}, fragment="calendar-labels")
    try:
        with transaction.atomic():
            lock_entry_labels()
            entry_type = get_object_or_404(EntryType, pk=pk) if pk is not None else None
            if entry_type and is_sick_day_name(entry_type.name):
                kind = "sick"
            if action == "delete":
                if kind or Day.objects.filter(entry_type=entry_type).exists():
                    raise ValidationError("This label can be archived to preserve calendar history.")
                label = entry_type.name
                entry_type.delete()
                result = "deleted"
            else:
                if kind:
                    target, _ = EntryKindColor.objects.get_or_create(kind=kind)
                    label = target.label or dict(KINDS)[kind]
                else:
                    target = entry_type
                    label = target.name
                target.archived = action == "archive"
                target.save(update_fields=["archived"])
                result = "archived" if target.archived else "restored"
    except ValidationError as error:
        messages.error(request, error.message)
    except IntegrityError:
        messages.error(request, "This label can be archived to preserve calendar history.")
    else:
        messages.success(request, f"{label} {result}.")
    return redirect(settings_url)


def create_entry_type(request):
    label = request.POST.get("name", "").strip()
    color = request.POST.get("color", "purple")
    if color not in dict(JobRole.COLORS):
        messages.error(request, "Choose a color from the list.")
    elif not label or len(label) > 60:
        messages.error(request, "Enter a type name of up to 60 characters.")
    else:
        try:
            with transaction.atomic():
                lock_entry_labels()
                if entry_name_taken(label):
                    raise ValidationError("An entry type with this name already exists.")
                return EntryType.objects.create(name=label, color=color)
        except (IntegrityError, ValidationError):
            messages.error(request, "An entry type with this name already exists.")
    return None


@admin
@require_POST
def add_entry_type(request):
    created = create_entry_type(request)
    if created:
        messages.success(request, f"Entry type {created.name} added.")
    return redirect(reverse("admin_settings", query={"panel": "entry-add"}, fragment="calendar-labels"))


@admin
@transaction.atomic
def entry(request):
    if request.method == "POST" and request.POST.get("action") == "add_type":
        created = create_entry_type(request)
        query = {"datum": request.GET.get("datum", "")}
        if created:
            messages.success(request, "The new type is selected for this entry.")
            query["vrsta"] = f"custom-{created.pk}"
        return redirect(reverse("entry", query=query))
    if request.method == "POST":
        lock_entry_labels()
    initial = {"start": request.GET.get("datum", ""), "kind": request.GET.get("vrsta", "free")}
    if "osoba" in request.GET:
        initial.update(scope="selected", workers=[request.GET["osoba"]])
    form = Entry(request.POST if request.method == "POST" else None, date_style=date_style(request.user), initial=initial)
    if request.method == "POST" and form.is_valid():
        data = form.cleaned_data
        try:
            with transaction.atomic():
                eligible = User.objects.filter(is_active=True) if data["scope"] == "all" else data["workers"]
                workers = list(eligible.order_by("pk"))
                kind, _, type_id = data["kind"].partition("-")
                holiday_name = data["holiday_name"] if kind == "holiday" else None
                insert_days(workers, data["start"], data["end"], kind, entry_type_id=type_id or None, is_paid=data["is_paid"],
                            holiday_name=holiday_name or "")
                record_change(request.user, "Calendar entry added", dict(form.fields["kind"].choices)[data["kind"]],
                              after=calendar_values(data["start"], data["end"],
                                                    ((worker, data["is_paid"]) for worker in workers),
                                                    holiday_name=holiday_name))
        except IntegrityError:
            form.add_error(None, "A selected member already has an absence on one of these dates. No entries were saved.")
        else:
            messages.success(request, "Entry saved.")
            if data["kind"] == "holiday" and request.GET.get("from") == "holidays":
                return redirect(reverse("holidays", query={"year": data["start"].year}))
            return redirect("/?dan="+data["start"].isoformat())
    return render(request, "form.html", {
        "form": form, "title": "New calendar entry", "button": "Save entry",
        "empty_message": "" if form.fields["kind"].choices else "No calendar entry types are available.",
    })


def sync_request_days(item, *, removed=False):
    statuses = set(item.day_set.values_list("is_paid", flat=True).distinct())
    item.is_paid = next(iter(statuses)) if len(statuses) == 1 else None
    fields = ["is_paid"]
    if removed:
        # Stale actions and queued notices refer to the old schedule.
        item.revision += 1
        fields.append("revision")
        if not statuses:
            item.status = "cancelled"
            fields.append("status")
    item.save(update_fields=fields)


@admin
@require_http_methods(["GET", "POST"])
@transaction.atomic
def edit_entry(request, pk):
    entries = Day.objects.exclude(kind="holiday", source__isnull=True).select_related("worker", "entry_type", "source")
    day = get_object_or_404(entries, pk=pk)
    source = None
    if request.method == "POST":
        if day.source_id:
            # Undo and delete also lock the approval before touching its calendar days.
            source = get_object_or_404(LeaveRequest.objects.select_for_update(), pk=day.source_id, status="approved")
        day = get_object_or_404(entries.select_for_update(of=("self",)), pk=pk)

    filters = {key: request.GET[key] for key in ("osoba", "rola") if key in request.GET}
    calendar_url = reverse("calendar", query={**filters, "dan": day.date.isoformat()})
    balance_url = balance_return_url(request, day)
    version = entry_version(day)
    if request.method == "POST" and request.POST.get("version") != version:
        messages.error(request, "This entry changed. Open it again to see the latest details.")
        return redirect(balance_url or calendar_url)

    label = day_label(day, entry_kind_names())
    if request.method == "POST":
        action = request.POST.get("action", "save")
        if action == "delete":
            before = calendar_values(day.date, day.date, [(day.worker, day.is_paid)])
            day.delete()
            if source:
                sync_request_days(source, removed=True)
            record_change(request.user, "Calendar entry deleted", label, before=before)
            messages.success(request, "Day deleted.")
            return redirect(balance_url or calendar_url)
        if action != "save":
            return HttpResponseBadRequest("Choose whether to save or delete the day.")
    form = CalendarEntryEdit(
        request.POST if request.method == "POST" else None,
        initial={"date": day.date, "is_paid": {None: "", True: "true", False: "false"}[day.is_paid]},
        date_style=date_style(request.user), approved=bool(day.source_id),
    )
    if request.method == "POST" and form.is_valid():
        new_date, paid = form.cleaned_data["date"], form.cleaned_data["is_paid"]
        try:
            with transaction.atomic():
                entries.filter(pk=pk).update(date=new_date, is_paid=paid)
                if source:
                    sync_request_days(source)
                record_change(request.user, "Calendar entry edited", label,
                              before=calendar_values(day.date, day.date, [(day.worker, day.is_paid)]),
                              after=calendar_values(new_date, new_date, [(day.worker, paid)]))
        except IntegrityError:
            form.add_error("date", "This member already has an entry on that date.")
        else:
            messages.success(request, "Entry saved.")
            return redirect(reverse("calendar", query={**filters, "dan": new_date.isoformat()}))

    return render(request, "entry_edit.html", {
        "day": day, "label": label, "form": form, "calendar_url": calendar_url, "version": version,
        "cancel_delete_url": balance_url,
        "last_scheduled_day": day.source_id and not day.source.day_set.exclude(pk=pk).exists(),
    })


@login_required
def mine(request):
    items = member_requests(request.user).select_related("reviewer").order_by("-pk")
    return render(request, "requests.html", {"items": labeled_requests(items)})


@login_required
@require_POST
def withdraw(request, pk):
    changed = member_requests(request.user).filter(pk=pk, status="pending").update(status="withdrawn")
    messages.info(request, "Request withdrawn." if changed else "This request cannot be withdrawn.")
    return redirect("mine")


@login_required
def queue(request):
    requests = reviewable_requests(request.user)
    if requests is None:
        raise PermissionDenied
    names = entry_kind_names()
    items = labeled_requests(requests.select_related("worker", "reviewer").order_by("-pk"), names)
    pto_by_worker = {}
    for item in items:
        if item.slack_test_started_by_id:
            notices = {notice.status: notice for notice in item.slackrequestnotice_set.all()}
            item.test_submission = notices.get("pending")
            item.test_decision = notices.get(item.status)
        elif item.status == "pending":
            if item.worker_id not in pto_by_worker:
                pto_by_worker[item.worker_id] = personal_pto_remaining(item.worker)
            remaining = pto_by_worker[item.worker_id]
            kind = "free" if item.kind == "vacation" else item.kind
            item.pto_balances = [
                (year, remaining.get(year, {}).get(kind))
                for year in range(item.start.year, item.end.year + 1)
            ]
            item.approve_as_pto = item.requested_pto and covers_pto(
                remaining, kind, item.start, item.end,
            )
            item.overlap = list(Day.objects.filter(date__range=(item.start, item.end)).exclude(worker=item.worker)
                                .select_related("worker", "entry_type").order_by("date", "worker__first_name"))
            for row in item.overlap:
                row.display_label = day_label(row, names)
    return render(request, "requests.html", {"items": sorted(items, key=lambda r: r.status != "pending"), "review": True})


@login_required
@require_POST
def decide(request, pk):
    requests = reviewable_requests(request.user)
    if requests is None:
        raise PermissionDenied
    item = get_object_or_404(requests.only("pk", "slack_test_started_by", "status"), pk=pk)
    choice = request.POST.get("choice")
    comment = request.POST.get("comment", "").strip()
    try:
        revision = int(request.POST.get("revision", 0))
    except ValueError:
        return HttpResponseBadRequest("Invalid request revision.")
    if choice not in ("approved","rejected") or len(comment)>2000:
        return HttpResponseBadRequest("Invalid decision or comment.")
    queue_url = reverse("queue")
    if item.slack_test_started_by_id:
        queue_url += f"#request-{pk}"
        if item.status == "pending" and not SlackRequestNotice.objects.filter(
            request=item, revision=revision, status="pending", sent_at__isnull=False,
        ).exists():
            messages.info(request, "Wait for Slack to accept the new-request message before approving the test.")
            return redirect(queue_url)
    try:
        with transaction.atomic():
            paid = request.POST.get("is_paid") == "on" if choice == "approved" and not item.slack_test_started_by_id else None
            changed = requests.filter(pk=pk, status="pending", revision=revision).update(status=choice, reviewer=request.user, decided=timezone.now(), comment=comment, decision_seen=False, is_paid=paid)
            if not changed:
                messages.info(request, "This request has already been reviewed or withdrawn.")
            else:
                item = LeaveRequest.objects.select_related("worker").get(pk=pk)
                if choice == "approved" and not item.slack_test_started_by_id:
                    insert_days([item.worker], item.start, item.end, item.kind, item, is_paid=item.is_paid)
                    record_change(request.user, "Leave approved", leave_label(item),
                                  after=calendar_values(item.start, item.end, [(item.worker, item.is_paid)]))
                queue_request_notices(item, request.build_absolute_uri("/"))
                messages.success(request, "Decision saved.")
    except IntegrityError:
        messages.error(request, "This member already has time off during this period. The request is still pending.")
    return redirect(queue_url)


@admin
@require_POST
def delete_request(request, pk):
    with transaction.atomic():
        item = reviewable_requests(request.user).select_for_update().filter(pk=pk).first()
        if not item:
            messages.info(request, "This request has already been deleted.")
        elif item.status != request.POST.get("status") or str(item.revision) != request.POST.get("revision"):
            messages.info(request, "The request has changed. Review it before deleting.")
        else:
            if item.status == "approved" and not item.slack_test_started_by_id:
                record_change(request.user, "Approved leave deleted", leave_label(item),
                              before=approved_leave_values(item))
            Day.objects.filter(source=item).delete()
            item.delete()
            messages.success(request, "Request deleted.")
    return redirect("queue")


@admin
@require_POST
def undo_decision(request, pk):
    with transaction.atomic():
        item = get_object_or_404(LeaveRequest.objects.select_for_update(), pk=pk, slack_test_started_by__isnull=True)
        if item.status not in ("approved", "rejected") or request.POST.get("revision") != str(item.revision):
            messages.info(request, "This decision has already changed. Review the latest request.")
            return redirect("queue")
        item.reversed_decisions.create(status=item.status, reviewer_id=item.reviewer_id, decided=item.decided,
                                       comment=item.comment, reversed_by=request.user, is_paid=item.is_paid)
        if item.status == "approved":
            record_change(request.user, "Leave approval undone", leave_label(item),
                          before=approved_leave_values(item))
        Day.objects.filter(source=item).delete()
        item.status = "pending"
        item.reviewer = item.decided = None
        item.comment = ""
        item.decision_seen = False
        item.is_paid = None
        item.revision += 1
        item.save(update_fields=["status", "reviewer", "decided", "comment", "decision_seen", "revision", "is_paid"])
    messages.success(request, "Decision undone. You can now review the request again.")
    return redirect("queue")


@admin
def registration_count(request):
    return JsonResponse({"count": PendingRegistration.objects.count()}, headers={"Cache-Control": "private, no-store"})


@admin
def team(request):
    form = Member(request.POST if request.method == "POST" else None)
    if request.method == "POST" and form.is_valid():
        d = form.cleaned_data
        try:
            with transaction.atomic():
                user = User.objects.create_user(d["username"], password=d["password"], first_name=d["name"], is_staff=d["role"]=="admin")
                MemberRole.objects.create(user=user, role=d["job_role"])
        except IntegrityError:
            form.add_error("username", "This username is already in use.")
        else:
            messages.success(request, "Account created.")
            return redirect("team")
    slack_test_members = set()
    slack_main_test_available = False
    if settings.SLACK_BOT_TOKEN and settings.SLACK_REMINDER_KEY:
        slack_test_members = set(active_slack_subscriptions().values_list("user_id", flat=True))
        slack_main_test_available = bool(main_admin_reminder_target())
    return render(request, "team.html", {"form": form, "roles": JobRole.objects.all(),
        "registrations": PendingRegistration.objects.select_related("user__job__role").order_by("pk"),
        "slack_test_members": slack_test_members, "slack_main_test_available": slack_main_test_available,
        "members": User.objects.filter(pending_registration__isnull=True).select_related("job__role").prefetch_related("approval_roles").order_by("-is_active","first_name","username")})


@admin
@require_POST
def send_member_slack_test(request, pk):
    if not settings.SLACK_BOT_TOKEN or not settings.SLACK_REMINDER_KEY:
        return HttpResponseBadRequest("Slack reminders are unavailable.")
    send_to = request.POST.get("send_to", "member")
    if send_to == "main_admin":
        member = get_object_or_404(User, pk=pk, is_active=True, pending_registration__isnull=True)
        recipient = main_admin_reminder_target()
        if recipient is None:
            return HttpResponseBadRequest("The main administrator's Slack reminders are unavailable.")
    elif send_to in ("member", "request_flow"):
        subscription = get_object_or_404(active_slack_subscriptions().select_related("user"), user_id=pk)
        member, recipient = subscription.user, subscription.member_id
    else:
        return HttpResponseBadRequest("Choose a recipient for the Slack test.")

    if send_to == "request_flow":
        if main_admin_reminder_target() is None:
            return HttpResponseBadRequest("The main administrator's Slack reminders are unavailable.")
        target = next_workday(timezone.localdate())
        with transaction.atomic():
            item, _ = LeaveRequest.objects.get_or_create(
                worker=member, slack_test_started_by=request.user, status="pending",
                defaults={"kind": "free", "start": target, "end": target},
            )
            queue_request_notices(item, request.build_absolute_uri("/"))
        return redirect(f"{reverse('queue')}#request-{item.pk}")

    member_name = name(member)
    to_main_admin = send_to == "main_admin"
    destination = "the main administrator" if to_main_admin else member_name
    example = f" for {member_name}" if to_main_admin else ""
    if send_test_reminder(
        recipient, (member_name,), footer="Sample reminder from Scale Up Vacation Tracker.",
    ):
        messages.success(request, f"Slack test{example} sent to {destination}.")
    else:
        messages.error(request, f"Slack did not confirm delivery of the test to {destination}.")
    return redirect("team")


@admin
@require_POST
def approval_scope(request, pk):
    if pk == request.user.pk:
        raise PermissionDenied
    form = ApprovalScope(request.POST)
    if not form.is_valid():
        return HttpResponseBadRequest("Select valid job roles.")
    with transaction.atomic():
        member = get_object_or_404(User.objects.select_for_update(), pk=pk, is_active=True, is_superuser=False)
        member.approval_roles.set(form.cleaned_data["roles"])
        if member.is_staff:
            member.is_staff = False
            member.save(update_fields=["is_staff"])
    messages.success(request, "Approval permissions saved.")
    return redirect("team")


@admin
@require_POST
def role_color(request, pk):
    form = AppearanceSettings(request.POST)
    if not form.is_valid():
        return HttpResponseBadRequest("Choose a valid name and color.")
    try:
        with transaction.atomic():
            role = get_object_or_404(JobRole.objects.select_for_update(), pk=pk)
            role.name = form.cleaned_data["name"] or role.name
            role.color = form.cleaned_data["color"]
            role.save(update_fields=["name", "color"])
    except IntegrityError:
        messages.error(request, "A role with this name already exists.")
    else:
        messages.success(request, f"Changes saved for {role.name}.")
    return redirect(reverse("admin_settings", query={"panel": "role-colors"}, fragment="job-roles"))


@admin
@require_POST
def delete_role(request, pk):
    try:
        with transaction.atomic():
            role = get_object_or_404(JobRole.objects.select_for_update(), pk=pk)
            if MemberRole.objects.filter(role=role).exists():
                raise ValidationError("Reassign the members using this role before deleting it.")
            if role.approvers.exists():
                raise ValidationError("Remove approval permissions for this role before deleting it.")
            label = role.name
            role.delete()
    except ValidationError as error:
        messages.error(request, error.message)
    except IntegrityError:
        messages.error(request, "This role is in use. Refresh Settings and try again.")
    else:
        messages.success(request, f"{label} deleted.")
    return redirect(reverse("admin_settings", query={"panel": "role-colors"}, fragment="job-roles"))


@admin
@require_POST
def add_role(request):
    name = request.POST.get("name", "").strip()
    color = request.POST.get("color", "")
    if not name or len(name) > 60 or color not in dict(JobRole.COLORS):
        messages.error(request, "Enter a role name of up to 60 characters and choose a color.")
    else:
        try:
            with transaction.atomic():
                JobRole.objects.create(name=name, color=color)
        except IntegrityError:
            messages.error(request, "A role with this name already exists.")
        else:
            messages.success(request, "Job role added.")
    return redirect(reverse("admin_settings", query={"panel": "role-add"}, fragment="job-roles"))


@admin
@require_POST
def assign_role(request, pk):
    member = get_object_or_404(User, pk=pk, is_active=True)
    form = RoleSelection(request.POST)
    if form.is_valid():
        MemberRole.objects.update_or_create(user=member, defaults={"role": form.cleaned_data["job_role"]})
        messages.success(request, "Job role saved.")
    else:
        messages.error(request, "Select an existing job role.")
    return redirect("team")


def register(request):
    if request.user.is_authenticated:
        return redirect("calendar")
    form = Registration(request.POST if request.method == "POST" else None)
    if request.method == "POST" and form.is_valid():
        data = form.cleaned_data
        try:
            with transaction.atomic():
                user = User.objects.create_user(username=data["email"], email=data["email"], first_name=data["name"],
                                                password=data["password"], is_active=False)
                PendingRegistration.objects.create(user=user)
                MemberRole.objects.create(user=user, role=data["job_role"])
        except IntegrityError:
            form.add_error("email", "This email address is already in use.")
        else:
            notice = "Registration submitted. Once an administrator approves your account, sign in with your email and password."
            if settings.SLACK_BOT_TOKEN and settings.SLACK_REMINDER_KEY:
                notice += " You can then connect Slack from My preferences."
            messages.success(request, notice)
            return redirect("login")
    return render(request, "form.html", {"form": form, "title": "Register", "button": "Request access"})


@admin
@require_POST
def approve_member(request, pk):
    with transaction.atomic():
        removed, _ = PendingRegistration.objects.filter(user_id=pk).delete()
        if removed:
            User.objects.filter(pk=pk).update(is_active=True)
    messages.info(request, "Access approved." if removed else "This registration is no longer pending.")
    return redirect("team")


@admin
@require_POST
def promote(request, pk):
    changed = User.objects.filter(pk=pk, is_active=True, is_staff=False).update(is_staff=True)
    messages.info(request, "Administrator access granted." if changed else "Access level unchanged.")
    return redirect("team")


@admin
@require_POST
def archive(request, pk):
    if pk == request.user.pk:
        messages.error(request, "You cannot archive your own account.")
    else:
        with transaction.atomic():
            member = get_object_or_404(User.objects.select_for_update(), pk=pk)
            member.is_active = False
            member.save(update_fields=["is_active"])
            LeaveRequest.objects.filter(worker=member,status="pending").update(status="withdrawn")
        messages.success(request, "Account archived.")
    return redirect("team")
