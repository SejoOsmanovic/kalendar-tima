from collections import defaultdict
from datetime import date

from django.contrib import messages
from django.contrib.auth.models import User
from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.http import HttpResponseBadRequest
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_http_methods, require_safe

from .change_history import calendar_values, record_change
from .entry_colors import entry_kind_names, lock_entry_labels
from .forms import BulkHolidayForm, HolidayEdit
from .models import Day
from .views import admin, balance_return_url, date_style, holiday_version, insert_days, name


def manual_holidays():
    return Day.objects.filter(kind="holiday", source__isnull=True)


@admin
@require_safe
def holiday_list(request):
    today = timezone.localdate()
    try:
        year_start = date(int(request.GET.get("year", today.year)), 1, 1)
    except (ValueError, OverflowError):
        return HttpResponseBadRequest("Invalid year.")

    groups = {}
    entries = manual_holidays().filter(date__year=year_start.year).select_related("worker").order_by(
        "date", "holiday_name", "worker__first_name", "worker__username",
    )
    for entry in entries:
        key = (entry.date, entry.holiday_name)
        groups.setdefault(key, []).append(entry)
    add_url = ""
    if "holiday" in entry_kind_names(active_only=True):
        add_date = today if year_start.year == today.year else year_start
        add_url = reverse("entry", query={"datum": add_date.isoformat(), "vrsta": "holiday", "from": "holidays"})
    return render(request, "holidays.html", {
        "year": year_start.year,
        "groups": [{"entries": entries, "mixed_pay": len({entry.is_paid for entry in entries}) > 1}
                   for entries in groups.values()],
        "add_url": add_url,
    })


@transaction.atomic
def assign_team_holidays(holidays, *, is_paid, actor, member_ids=None):
    lock_entry_labels()
    if "holiday" not in entry_kind_names(active_only=True):
        raise ValidationError("Restore the holiday label in Settings to add holidays.")
    workers = User.objects.filter(is_active=True, pending_registration__isnull=True).only(
        "id", "first_name", "last_name", "username",
    ).select_for_update(of=("self",)).order_by("pk")
    if member_ids is not None:
        workers = workers.filter(pk__in=member_ids)
    members = {worker.pk: worker for worker in workers}
    if member_ids is not None and members.keys() != member_ids:
        raise ValidationError("Some selected members are no longer active. Review the selection and try again.")
    if not members:
        raise ValidationError("There are no active team members.")
    saved = set()
    existing = Day.objects.select_for_update().filter(worker_id__in=members, date__in=holidays).order_by("pk")
    for member_id, day, kind, holiday_name in existing.values_list("worker_id", "date", "kind", "holiday_name"):
        if kind != "holiday" or holiday_name != holidays[day]:
            raise ValidationError(f"{name(members[member_id])} already has a different entry on {day.isoformat()}.")
        saved.add((member_id, day))

    dates = sorted(holidays.items())
    entries = [
        Day(worker=worker, date=day, kind="holiday", holiday_name=holiday_name, is_paid=is_paid)
        for member_id, worker in members.items()
        for day, holiday_name in dates
        if (member_id, day) not in saved
    ]
    Day.objects.bulk_create(entries, batch_size=1000)
    new_members = defaultdict(list)
    for entry in entries:
        new_members[entry.date].append((entry.worker, entry.is_paid))
    for day, assignments in sorted(new_members.items()):
        record_change(actor, "Holiday assigned", holidays[day] or "Holiday",
                      after=calendar_values(day, day, assignments, holiday_name=holidays[day]))
    return len(entries)


@admin
@require_http_methods(["GET", "POST"])
def add_holidays(request, year):
    if not 1 <= year <= 9999:
        return HttpResponseBadRequest("Invalid year.")
    list_url = reverse("holidays", query={"year": year})
    if "holiday" not in entry_kind_names(active_only=True):
        messages.error(request, "Restore the holiday label in Settings to add holidays.")
        return redirect(list_url)
    form = BulkHolidayForm(
        request.POST if request.method == "POST" else None,
        initial={"year": year}, date_style=date_style(request.user),
    )
    if request.method == "POST" and form.is_valid():
        data = form.cleaned_data
        member_ids = {member.pk for member in data["workers"]} if data["scope"] == "selected" else None
        try:
            added = assign_team_holidays(data["holidays"], is_paid=data["is_paid"], actor=request.user, member_ids=member_ids)
        except ValidationError as exc:
            form.add_error("holidays", exc)
        except IntegrityError:
            form.add_error("holidays", "A calendar entry changed during saving. Review the dates and try again.")
        else:
            recipients = "all active team members" if member_ids is None else "the selected team members"
            if added:
                messages.success(request, f"Holidays saved for {recipients}.")
            else:
                messages.info(request, f"These holidays are already assigned to {recipients}.")
            return redirect(reverse("holidays", query={"year": data["year"]}))
    return render(request, "holidays_add.html", {"form": form, "list_url": list_url})


def holiday_values(entries):
    first = entries[0]
    return calendar_values(first.date, first.date, ((entry.worker, entry.is_paid) for entry in entries),
                           holiday_name=first.holiday_name)


@admin
@require_http_methods(["GET", "POST"])
@transaction.atomic
def edit_holiday(request, pk):
    holiday = get_object_or_404(manual_holidays(), pk=pk)
    individual = request.GET.get("member") == "1"
    group = manual_holidays().filter(pk=pk) if individual else manual_holidays().filter(
        date=holiday.date, holiday_name=holiday.holiday_name,
    )
    if request.method == "POST":
        group = group.select_related("worker").select_for_update(of=("self",))
    entries = list(group.order_by("pk"))
    version = holiday_version(entries)
    list_url = reverse("holidays", query={"year": holiday.date.year})
    balance_url = balance_return_url(request, holiday) if individual else None
    if not entries or (request.method == "POST" and request.POST.get("version") != version):
        messages.error(request, "This holiday changed. Open it again to see the latest entries.")
        return redirect(balance_url or list_url)

    member_ids = [entry.worker_id for entry in entries]
    pay_statuses = {entry.is_paid for entry in entries}
    pay_choice = "keep" if len(pay_statuses) > 1 else {None: "", True: "true", False: "false"}[entries[0].is_paid]
    initial = {
        "start": holiday.date.isoformat(), "holiday_name": holiday.holiday_name,
        "is_paid": pay_choice, "workers": member_ids,
    }
    form = HolidayEdit(
        request.POST if request.method == "POST" else None, initial=initial,
        date_style=date_style(request.user), member_ids=member_ids, individual=individual,
    )
    if request.method == "POST":
        action = request.POST.get("action")
        saved_entries = Day.objects.filter(pk__in=[entry.pk for entry in entries])
        if action == "delete":
            saved_entries.delete()
            record_change(request.user, "Holiday deleted", holiday.holiday_name or "Holiday", before=holiday_values(entries))
            messages.success(request, "Holiday deleted.")
            return redirect(balance_url or list_url)
        if action != "save":
            return HttpResponseBadRequest("Choose whether to save or delete the holiday.")
        if form.is_valid():
            data = form.cleaned_data
            workers = list(data["workers"])
            selected_ids = [worker.pk for worker in workers]
            added_workers = [worker for worker in workers if worker.pk not in member_ids]
            start, holiday_name = data["start"], data["holiday_name"]
            changes = {"date": start, "holiday_name": holiday_name}
            if data["is_paid"] != "keep":
                changes["is_paid"] = {"": None, "true": True, "false": False}[data["is_paid"]]
            try:
                with transaction.atomic():
                    saved_entries.exclude(worker_id__in=selected_ids).delete()
                    saved_entries.filter(worker_id__in=selected_ids).update(**changes)
                    insert_days(added_workers, start, start, "holiday", holiday_name=holiday_name, is_paid=changes.get("is_paid", True))
                    updated = list(manual_holidays().filter(worker_id__in=selected_ids, date=start).select_related("worker"))
                    record_change(request.user, "Holiday edited", holiday.holiday_name or "Holiday",
                                  before=holiday_values(entries), after=holiday_values(updated))
            except IntegrityError:
                form.add_error(None, "A selected member already has an absence on that date. The holiday was not changed.")
            else:
                messages.success(request, "Holiday saved.")
                return redirect(reverse("holidays", query={"year": start.year}))

    return render(request, "holiday_edit.html", {
        "holiday": holiday, "member_count": len(entries), "individual": individual,
        "list_url": list_url, "version": version, "form": form, "cancel_delete_url": balance_url,
    })
