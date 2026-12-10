from datetime import date
from unittest.mock import patch

from django.contrib.auth.models import User
from django.test import TestCase
from django.urls import reverse

from .balances import balances
from .forms import Ask
from .models import AnnualAllowance, Day, EntryKindColor, EntryType, JobRole, LeaveRequest, MemberRole


class AnnualBalanceTests(TestCase):
    def setUp(self):
        self.admin = User.objects.create_user("owner", is_staff=True)
        self.worker = User.objects.create_user("member")
        self.allowance = AnnualAllowance.objects.create(worker=self.worker, year=2026, days_off=5, sick_days=5, holidays=2)

    @patch("tim.balances.timezone.localdate", return_value=date(2026, 11, 24))
    def test_weekdays_legacy_vacation_and_separate_categories(self, today):
        for day, kind in [(20, "free"), (21, "free"), (22, "vacation"), (23, "vacation"), (25, "free"), (26, "sick"), (27, "holiday")]:
            Day.objects.create(worker=self.worker, date=date(2026, 11, day), kind=kind, is_paid=True)
        Day.objects.create(worker=self.worker, date=date(2027, 1, 4), kind="free")
        rows = balances(self.worker, 2026)
        self.assertEqual((rows[0]["used"], rows[0]["reserved"], rows[0]["remaining"]), (2, 1, 2))
        self.assertEqual(rows[1]["remaining"], 4)
        self.assertEqual(rows[2]["remaining"], 1)
        self.assertIsNone(balances(self.worker, 2027)[0]["remaining"])
        self.client.force_login(self.worker)
        page = self.client.get("/balances/?year=2026")
        self.assertContains(page, "Weekend · not counted")
        self.assertContains(page, "<strong>Total</strong>")
        self.assertContains(page, "<strong>5 days</strong>")
        self.assertContains(page, '<p class="helptext">2 used · 3 reserved</p>')
        self.assertContains(self.client.get("/balances/?year=2027"), "<strong>1 day</strong>")
        self.assertContains(self.client.get("/balances/?year=2028"), "<strong>0 days</strong>")

    @patch("tim.balances.timezone.localdate", return_value=date(2026, 12, 9))
    def test_pto_checkbox_follows_the_allowance_for_each_leave_type(self, today):
        self.allowance.days_off = 1
        self.allowance.sick_days = 1
        self.allowance.save()
        for day, kind, paid in (
            (9, "free", False), (10, "vacation", None), (11, "free", True),
            (12, "sick", True), (14, "holiday", True), (15, "sick", False),
        ):
            Day.objects.create(worker=self.worker, date=date(2026, 12, day), kind=kind, is_paid=paid)
        self.client.force_login(self.worker)
        for kind, day, checked in (
            ("free", "2026-12-17", False), ("sick", "2026-12-17", True),
            ("sick", "2026-12-19", False), ("sick", "2027-01-04", False),
        ):
            with self.subTest(kind=kind, day=day):
                page = self.client.get(reverse("ask", query={"datum": day, "vrsta": kind}))
                checkbox = page.context["form"]["requested_pto"]
                self.assertIs(checkbox.value(), checked)
                self.assertIs(checkbox.field.widget.attrs["disabled"], not checked)
                self.assertEqual(page.context["pto_balances"]["remaining"], {2026: {"free": 0, "sick": 1}})

        Day.objects.create(worker=self.worker, date=date(2026, 12, 16), kind="sick", is_paid=True)
        page = self.client.get(reverse("ask", query={"datum": "2026-12-17", "vrsta": "sick"}))
        self.assertFalse(page.context["form"]["requested_pto"].value())

    def test_reviewer_can_choose_pto_after_the_allowance_runs_out(self):
        self.allowance.days_off = 1
        self.allowance.save()
        self.client.force_login(self.worker)
        for day in (10, 11):
            self.assertRedirects(self.client.post(reverse("ask"), {
                "kind": "free", "start": f"12/{day}/2026", "requested_pto": "on",
            }), reverse("mine"))
        first, second = LeaveRequest.objects.filter(worker=self.worker).order_by("start")
        self.assertTrue(first.requested_pto and second.requested_pto)
        self.assertFalse(Day.objects.exists())

        self.client.force_login(self.admin)
        queue = reverse("queue")
        page = self.client.get(queue)
        self.assertContains(page, '<input type="checkbox" name="is_paid" checked>', count=2)
        self.assertContains(page, "(1 day remaining)", count=2)
        self.client.post(reverse("decide", args=[first.pk]), {"choice": "approved", "is_paid": "on"})
        page = self.client.get(queue)
        self.assertContains(page, '<input type="checkbox" name="is_paid">')
        self.assertContains(page, "(0 days remaining)")
        self.client.post(reverse("decide", args=[second.pk]), {"choice": "approved"})
        self.assertIs(Day.objects.get(source=second).is_paid, False)
        self.assertEqual(balances(self.worker, 2026)[0]["remaining"], 0)

        self.client.force_login(self.worker)
        response = self.client.post(reverse("ask"), {
            "kind": "free", "start": "12/14/2026", "requested_pto": "on",
        }, follow=True)
        self.assertContains(response, "Your request was submitted without PTO")
        unpaid = LeaveRequest.objects.get(worker=self.worker, status="pending")
        self.assertFalse(unpaid.requested_pto)
        self.client.force_login(self.admin)
        self.assertContains(self.client.get(queue), '<input type="checkbox" name="is_paid">')
        self.client.post(reverse("decide", args=[unpaid.pk]), {"choice": "approved", "is_paid": "on"})
        self.assertIs(Day.objects.get(source=unpaid).is_paid, True)
        self.assertEqual(balances(self.worker, 2026)[0]["remaining"], -1)

    def test_review_shows_pto_for_the_requests_leave_type_and_years(self):
        self.allowance.sick_days = 2
        self.allowance.save()
        AnnualAllowance.objects.create(worker=self.worker, year=2027, sick_days=3)
        Day.objects.create(worker=self.worker, date=date(2026, 12, 10), kind="sick", is_paid=True)
        LeaveRequest.objects.create(
            worker=self.worker, kind="sick", requested_pto=False,
            start=date(2026, 12, 31), end=date(2027, 1, 4),
        )
        LeaveRequest.objects.create(
            worker=self.worker, kind="free", start=date(2026, 12, 28), end=date(2026, 12, 28),
        )
        colleague = User.objects.create_user("colleague")
        LeaveRequest.objects.create(
            worker=colleague, kind="sick", start=date(2026, 12, 30), end=date(2026, 12, 30),
        )

        self.client.force_login(self.admin)
        page = self.client.get(reverse("queue"))
        self.assertContains(page, "(1 day remaining in 2026 · 3 days remaining in 2027)")
        self.assertContains(page, "(5 days remaining)")
        self.assertContains(page, "(no allowance set)")

        self.client.force_login(self.worker)
        self.assertNotContains(self.client.get(reverse("mine")), "days remaining")

    def test_admin_deletes_individual_scheduled_days_from_the_member_balance(self):
        start, end = date(2026, 12, 9), date(2026, 12, 10)
        request = LeaveRequest.objects.create(
            worker=self.worker, kind="free", status="approved", start=start, end=end,
        )
        free = Day.objects.create(worker=self.worker, date=start, kind="free", source=request)
        remaining = Day.objects.create(worker=self.worker, date=end, kind="free", source=request)
        sick = Day.objects.create(worker=self.worker, date=date(2026, 12, 11), kind="sick")
        holiday = Day.objects.create(worker=self.worker, date=date(2026, 12, 14), kind="holiday", holiday_name="Company holiday")
        colleague_holiday = Day.objects.create(worker=self.admin, date=holiday.date, kind="holiday", holiday_name=holiday.holiday_name)
        url = reverse("member_balance", args=[self.worker.pk], query={"year": 2026})

        self.client.force_login(self.admin)
        page = self.client.get(url)
        self.assertContains(page, 'aria-haspopup="dialog">Delete day</a>', count=4)
        self.assertContains(page, "<strong>4 days</strong>")
        rows = {day.pk: day for day in page.context["history"]}
        self.assertIn("member=1", rows[holiday.pk].delete_url)
        for day in (free, sick, holiday):
            row = rows[day.pk]
            self.assertRedirects(self.client.post(row.delete_url, {
                "action": "delete", "version": row.delete_version,
            }), f"{url}#scheduled-days")
        self.assertEqual(set(Day.objects.values_list("pk", flat=True)), {remaining.pk, colleague_holiday.pk})
        self.assertContains(self.client.get(url), "<strong>1 day</strong>")

        self.client.force_login(self.worker)
        self.assertNotContains(self.client.get(reverse("my_balance", query={"year": 2026})), "data-delete-day")

    def test_permissions_validation_and_year_isolation(self):
        url = f"/tim/{self.worker.pk}/balances/?year=2026"
        self.client.force_login(self.worker)
        self.assertEqual(self.client.post(url, {"year":2026,"days_off":99,"sick_days":99,"holidays":99}).status_code, 403)
        self.assertEqual(self.client.get(f"/tim/{self.admin.pk}/balances/").status_code, 403)
        role = JobRole.objects.first()
        MemberRole.objects.create(user=self.worker, role=role)
        approver = User.objects.create_user("approver")
        role.approvers.add(approver)
        self.client.force_login(approver)
        self.assertEqual(self.client.get(url).status_code, 200)
        self.assertEqual(self.client.post(url, {}).status_code, 403)
        self.client.force_login(self.admin)
        self.client.post(url, {"year":2026,"days_off":-1,"sick_days":5,"holidays":2})
        self.allowance.refresh_from_db()
        self.assertEqual(self.allowance.days_off, 5)
        self.client.post(url, {"year":2027,"days_off":10,"sick_days":6,"holidays":8})
        self.assertEqual(AnnualAllowance.objects.get(worker=self.worker, year=2027).days_off, 10)
        self.assertEqual(self.client.get("/balances/?year=invalid").status_code, 400)

    @patch("tim.balances.timezone.localdate", return_value=date(2026, 12, 3))
    def test_each_balance_card_saves_only_its_annual_allowance(self, today):
        Day.objects.create(worker=self.worker, date=date(2026, 12, 2), kind="sick", is_paid=True)
        self.client.force_login(self.admin)
        url = reverse("member_balance", args=[self.worker.pk], query={"year": 2026})
        page = self.client.get(url)
        for category in ("days_off", "sick_days", "holidays"):
            self.assertContains(page, f'name="category" value="{category}"')

        for category, value in (("days_off", 6), ("sick_days", 7), ("holidays", 4)):
            payload = {"year": 2026, "category": category, "days_off": 99, "sick_days": 99, "holidays": 99}
            payload[category] = value
            self.assertRedirects(self.client.post(url, payload), url)
        self.allowance.refresh_from_db()
        self.assertEqual((self.allowance.days_off, self.allowance.sick_days, self.allowance.holidays), (6, 7, 4))
        self.assertEqual(balances(self.worker, 2026)[1]["remaining"], 6)
        self.assertEqual(Day.objects.filter(worker=self.worker).count(), 1)

        invalid = self.client.post(url, {"year": 2026, "category": "sick_days", "sick_days": -1})
        self.assertContains(invalid, 'class="balance-editor" open')
        self.assertEqual(AnnualAllowance.objects.get(pk=self.allowance.pk).sick_days, 7)
        self.client.force_login(self.worker)
        self.assertNotContains(self.client.get(reverse("my_balance")), "balance-editor")
        self.assertEqual(self.client.post(url, {"year": 2026, "category": "sick_days", "sick_days": 10}).status_code, 403)

    def test_cross_year_request_and_withdrawal(self):
        self.client.force_login(self.worker)
        self.client.post("/trazi/", {"kind":"free", "start":"12/31/2026", "end":"01/04/2027"})
        item = LeaveRequest.objects.get(worker=self.worker)
        self.client.post(f"/moji/{item.pk}/povuci/")
        self.assertEqual(balances(self.worker,2026)[0]["remaining"],5)
        self.client.post("/trazi/", {"kind":"free", "start":"12/31/2026", "end":"01/04/2027"})
        item = LeaveRequest.objects.latest("pk")
        AnnualAllowance.objects.create(worker=self.worker, year=2027, days_off=1)
        self.client.force_login(self.admin)
        self.client.post(f"/zahtjevi/{item.pk}/odluka/", {"choice": "approved", "is_paid": "on"})
        self.assertEqual(balances(self.worker,2026)[0]["remaining"],4)
        self.assertEqual(balances(self.worker,2027)[0]["remaining"],-1)

    def test_existing_custom_sick_days_keep_their_color_and_count(self):
        from importlib import import_module
        from django.apps import apps
        entry_type = EntryType.objects.create(name="Sick days", color="pink")
        day = Day.objects.create(worker=self.worker, date=date(2026, 11, 24), kind="custom", entry_type=entry_type, is_paid=True)
        import_module("tim.migrations.0017_classify_existing_sick_days").classify_sick_days(apps, None)
        day.refresh_from_db()
        self.assertEqual(day.kind, "sick")
        self.assertEqual(day.badge_class, "custom role-pink")
        self.assertEqual(balances(self.worker,2026)[1]["remaining"],4)

    def test_decisions_manual_entries_and_reversal_drive_balance(self):
        self.client.force_login(self.admin)
        item = LeaveRequest.objects.create(worker=self.worker, start=date(2026,11,20), end=date(2026,11,23), kind="free")
        decide = f"/zahtjevi/{item.pk}/odluka/"
        self.assertEqual(balances(self.worker,2026)[0]["remaining"],5)
        self.client.post(decide, {"choice": "approved", "is_paid": "on"})
        self.assertEqual(balances(self.worker,2026)[0]["remaining"],3)
        self.client.post(decide, {"choice":"approved"})
        self.assertEqual(balances(self.worker,2026)[0]["remaining"],3)
        self.client.post(f"/zahtjevi/{item.pk}/undo/", {"revision":"0"})
        self.assertEqual(balances(self.worker,2026)[0]["remaining"],5)
        self.client.post(decide, {"choice":"rejected","revision":"1"})
        self.assertEqual(balances(self.worker,2026)[0]["remaining"],5)
        self.client.post("/unos/", {
            "kind": "sick", "start": "11/24/2026", "scope": "selected", "workers": [self.worker.pk], "is_paid": "on",
        })
        self.assertEqual(balances(self.worker,2026)[1]["remaining"],4)
        item = LeaveRequest.objects.create(worker=self.worker, start=date(2026,11,25), end=date(2026,11,25), kind="sick")
        self.client.post(f"/zahtjevi/{item.pk}/odluka/", {"choice": "approved", "is_paid": "on"})
        self.assertEqual(balances(self.worker,2026)[1]["remaining"],3)
        self.client.post(f"/zahtjevi/{item.pk}/delete/", {"status":"approved","revision":"0"})
        self.assertEqual(balances(self.worker,2026)[1]["remaining"],4)
        self.assertEqual(list(Ask().fields["kind"].choices), [("free", "Days off"), ("sick", "Sick Day")])


class CalendarEntryTests(TestCase):
    def setUp(self):
        self.admin = User.objects.create_user("owner", is_staff=True)
        self.worker = User.objects.create_user("member")

    def test_color_editor_lists_builtin_and_custom_labels_for_full_admins(self):
        EntryType.objects.create(name="Sick days", color="pink")
        custom = EntryType.objects.create(name="Training", color="teal")
        self.client.force_login(self.admin)
        settings_url = reverse("admin_settings")
        page = self.client.get(settings_url)
        self.assertEqual([item["name"] for item in page.context["color_labels"]],
                         ["Days off", "Sick Day", "Holiday", "Company closure", "Training"])
        self.assertContains(page, 'aria-label="Edit label Sick Day"')
        self.assertContains(page, 'class="tag custom role-pink">Sick Day</strong>')
        entry = self.client.get(reverse("entry"))
        self.assertContains(entry, f'{settings_url}#calendar-labels')
        self.assertNotContains(entry, 'aria-label="Edit label Sick Day"')
        team = self.client.get(reverse("team"))
        self.assertContains(team, f'{settings_url}#job-roles')
        self.assertNotContains(team, "Change a job role’s color")
        holiday_color = reverse("builtin_type_color", args=["holiday"])
        self.assertEqual(self.client.post(holiday_color, {"color": "unknown"}).status_code, 400)

        JobRole.objects.get(name="Video Editor").approvers.add(self.worker)
        self.client.force_login(self.worker)
        self.assertEqual(self.client.get(settings_url).status_code, 403)
        self.assertNotContains(self.client.get(reverse("calendar")), f'href="{settings_url}"')
        self.assertEqual(self.client.post(holiday_color, {"color": "blue"}).status_code, 403)
        self.assertEqual(self.client.post(reverse("type_color", args=[custom.pk]), {"color": "blue"}).status_code, 403)
        self.assertEqual(self.client.post(reverse("add_entry_type"), {"name": "Training", "color": "blue"}).status_code, 403)
        self.assertFalse(EntryKindColor.objects.exists())

    def test_admin_can_add_a_job_role_and_an_entry_type_from_settings(self):
        self.client.force_login(self.admin)
        role = self.client.post(reverse("add_role"), {"name": "Designer", "color": "purple"}, follow=True)
        self.assertContains(role, 'class="tag role-purple">Designer</span>')
        self.assertContains(role, '<h1>Settings</h1>')
        entry_type = self.client.post(reverse("add_entry_type"), {"name": "Training", "color": "teal"}, follow=True)
        self.assertContains(entry_type, 'class="tag custom role-teal">Training</span>')
        entry = self.client.get(reverse("entry"))
        self.assertIn((f"custom-{EntryType.objects.get(name='Training').pk}", "Training"), entry.context["form"].fields["kind"].choices)

    @patch("tim.views.timezone.localdate", return_value=date(2026, 12, 9))
    def test_builtin_colors_apply_to_existing_entries_legend_and_balance(self, today):
        self.client.force_login(self.admin)
        for day, kind in enumerate(["vacation", "sick", "holiday", "closed"], start=9):
            Day.objects.create(worker=self.worker, date=date(2026, 12, day), kind=kind,
                               holiday_name="Company break" if kind == "holiday" else "")

        picks = {"free": "green", "sick": "blue", "holiday": "teal", "closed": "purple"}
        for kind, color in picks.items():
            response = self.client.post(reverse("builtin_type_color", args=[kind]), {"color": color}, follow=True)
            self.assertContains(response, 'id="entry-type-colors" class="settings-control" open')

        calendar = self.client.get(reverse("calendar", query={"dan": "2026-12-10"}))
        self.assertEqual([badge for badge, _ in calendar.context["legend"]],
                         [f"custom role-{color}" for color in picks.values()])
        self.assertContains(calendar, 'class="tag custom role-teal">Company break</span>')
        cells = {cell["date"].day: cell for cell in calendar.context["cells"] if cell["date"].month == 12}
        for day, color in enumerate(picks.values(), start=9):
            self.assertEqual(cells[day]["kinds"][0][0], f"custom role-{color}")

        balance = self.client.get(reverse("member_balance", args=[self.worker.pk], query={"year": 2026}))
        self.assertContains(balance, 'class="tag custom role-green">Days off</span>')
        self.assertContains(balance, 'class="tag custom role-blue">Sick Day</span>')
        self.assertContains(balance, 'class="tag custom role-teal">Holiday (Company break)</span>')

    def test_preloaded_day_details_respect_role_filters_and_pay_visibility(self):
        editor = JobRole.objects.get(name="Video Editor")
        colleague = User.objects.create_user("colleague")
        MemberRole.objects.create(user=colleague, role=editor)
        date_with_entries = date(2026, 12, 10)
        holiday = Day.objects.create(worker=colleague, date=date_with_entries, kind="holiday", is_paid=True)
        Day.objects.create(worker=self.admin, date=date_with_entries, kind="free")
        url = reverse("calendar", query={"dan": "2026-12-09", "rola": editor.pk})

        self.client.force_login(self.worker)
        page = self.client.get(url)
        cell = next(cell for cell in page.context["cells"] if cell["date"] == date_with_entries)
        self.assertEqual(cell["rows"], [holiday])
        self.assertContains(page, '<template data-day-records="2026-12-10">')
        self.assertNotContains(page, "PTO (paid)")
        self.assertNotContains(page, "Edit holiday for colleague")

        self.client.force_login(self.admin)
        page = self.client.get(url)
        self.assertContains(page, "PTO (paid)")
        self.assertContains(page, "Edit holiday for colleague")

    def test_admin_can_open_a_prefilled_entry_for_the_selected_date(self):
        self.client.force_login(self.admin)
        for day, label, kind in ((10, "Add Sick Day", "sick"), (11, "Add Holiday", "holiday")):
            with self.subTest(kind=kind):
                selected = date(2026, 12, day)
                calendar = self.client.get(reverse("calendar", query={"dan": selected.isoformat(), "osoba": self.worker.pk}))
                self.assertContains(calendar, label)
                url = dict(calendar.context["entry_shortcuts"])[label]
                form = self.client.get(url).context["form"]
                self.assertEqual(form["kind"].value(), kind)
                self.assertEqual(form["start"].value(), f"12/{day}/2026")
                self.assertEqual(form["scope"].value(), "selected")
                self.assertEqual(form["workers"].value(), [str(self.worker.pk)])
                follow = self.client.post(url, {
                    "kind": kind, "start": f"12/{day}/2026", "scope": "selected", "workers": [self.worker.pk],
                    "is_paid": True, "holiday_name": "Team holiday",
                }, follow=True)
                self.assertContains(follow, "Entry saved.")
                entry = Day.objects.get(worker=self.worker, date=selected)
                self.assertEqual(entry.kind, kind)
                self.assertTrue(entry.is_paid)
                self.assertEqual(entry.holiday_name, "Team holiday" if kind == "holiday" else "")
                self.assertIsNone(entry.source_id)
        self.client.force_login(self.worker)
        self.assertNotContains(self.client.get(reverse("calendar")), "Add Sick Day")
        self.assertEqual(self.client.get(url).status_code, 403)

    def test_calendar_dialog_lists_administrative_entry_types(self):
        training = EntryType.objects.create(name="Training", color="blue")
        EntryType.objects.create(name="Sick days", color="pink")
        url = reverse("calendar", query={"dan": "2026-12-17", "osoba": self.worker.pk})
        self.client.force_login(self.admin)
        page = self.client.get(url)
        self.assertContains(page, 'id="calendar-entry-dialog"')
        choices = dict(page.context["quick_entry_options"])
        self.assertEqual(set(choices), {"Days off", "Sick Day", "Holiday", "Company closure", "Training"})
        self.assertEqual(choices["Training"], reverse("entry", query={
            "datum": "2026-12-17", "osoba": self.worker.pk, "vrsta": f"custom-{training.pk}",
        }))

    def test_member_can_request_time_off_from_the_calendar_dialog(self):
        self.client.force_login(self.worker)
        date_selected = date(2026, 12, 17)
        page = self.client.get(reverse("calendar", query={
            "dan": date_selected.isoformat(), "osoba": self.admin.pk,
        }))
        self.assertContains(page, 'id="calendar-entry-heading">Request time off')
        choices = dict(page.context["quick_entry_options"])
        self.assertEqual(choices, {
            label: reverse("ask", query={"datum": date_selected.isoformat(), "vrsta": kind})
            for label, kind in (("Days off", "free"), ("Sick Day", "sick"))
        })
        url = choices["Sick Day"]
        form = self.client.get(url).context["form"]
        self.assertEqual(form["kind"].value(), "sick")
        self.assertEqual(form["start"].value(), "12/17/2026")
        self.assertRedirects(self.client.post(url, {
            "kind": "sick", "start": "12/17/2026", "worker": self.admin.pk,
        }), reverse("mine"))
        item = LeaveRequest.objects.get()
        self.assertEqual((item.worker_id, item.start, item.end, item.kind, item.status),
                         (self.worker.pk, date_selected, date_selected, "sick", "pending"))
        self.assertFalse(Day.objects.exists())

    def test_calendar_uses_the_existing_sick_day_color_for_one_sick_day_label(self):
        self.client.force_login(self.admin)
        EntryType.objects.create(name="Sick Day", color="purple")
        legacy = EntryType.objects.create(name="Sick days", color="pink")
        selected = date(2026, 12, 10)
        Day.objects.create(worker=self.worker, date=selected, kind="sick")
        Day.objects.create(worker=self.admin, date=selected, kind="sick", entry_type=legacy)

        page = self.client.get(reverse("calendar", query={"dan": selected.isoformat()}))
        self.assertNotContains(page, "Sick days")
        self.assertEqual([tag for tag in page.context["legend"] if tag[1] == "Sick Day"], [("custom role-purple", "Sick Day")])
        cell = next(cell for cell in page.context["cells"] if cell["date"] == selected)
        self.assertEqual(cell["kinds"], [("custom role-purple", "Sick Day", False)])
