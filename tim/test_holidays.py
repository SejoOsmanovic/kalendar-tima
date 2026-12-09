from datetime import date

from django.contrib.auth.models import User
from django.test import TestCase
from django.urls import reverse

from .models import DatePreference, Day, JobRole, LeaveRequest, PendingRegistration


class HolidayManagementTests(TestCase):
    def setUp(self):
        self.admin = User.objects.create_user("owner", is_staff=True)
        self.first = User.objects.create_user("one", first_name="First")
        self.second = User.objects.create_user("two", first_name="Second")
        self.holiday_date = date(2027, 4, 12)
        self.list_url = reverse("holidays", query={"year": self.holiday_date.year})
        self.client.force_login(self.admin)

    def holiday(self, worker, *, name="Spring holiday"):
        return Day.objects.create(worker=worker, date=self.holiday_date, kind="holiday", holiday_name=name)

    def test_admin_plans_holidays_without_a_leave_request(self):
        page = self.client.get(self.list_url)
        self.assertContains(page, "Add Holiday")
        entry_url = page.context["add_url"]
        form = self.client.get(entry_url).context["form"]
        self.assertEqual(form["kind"].value(), "holiday")
        self.assertTrue(form["is_paid"].value())
        self.assertRedirects(self.client.post(entry_url, {
            "kind": "holiday", "start": "04/12/2027", "scope": "all", "holiday_name": "Spring holiday",
        }), self.list_url)

        self.assertEqual(Day.objects.filter(date=self.holiday_date, kind="holiday", source__isnull=True, is_paid=True).count(), 3)
        self.assertFalse(LeaveRequest.objects.exists())
        page = self.client.get(self.list_url)
        self.assertContains(page, "3 team members")
        self.assertContains(page, "First")
        self.assertContains(page, "Second")
        self.assertNotContains(self.client.get(reverse("holidays", query={"year": 2026})), "Spring holiday")

        JobRole.objects.first().approvers.add(self.first)
        self.client.force_login(self.first)
        self.assertNotContains(self.client.get(reverse("calendar")), "Manage holidays")
        self.assertEqual(self.client.get(self.list_url).status_code, 403)
        edit_url = reverse("edit_holiday", args=[Day.objects.get(worker=self.first).pk])
        self.assertEqual(self.client.post(edit_url, {"action": "delete"}).status_code, 403)
        self.client.post(reverse("ask"), {"kind": "holiday", "start": "04/12/2027"})
        self.assertFalse(LeaveRequest.objects.exists())

    def test_group_edit_moves_date_and_changes_members_in_one_save(self):
        keep = self.holiday(self.first)
        remove = self.holiday(self.second)
        unrelated = self.holiday(self.admin, name="Separate holiday")
        edit_url = reverse("edit_holiday", args=[keep.pk])
        response = self.client.get(edit_url)
        self.assertContains(response, 'aria-haspopup="dialog">Delete holiday</a>')
        self.assertContains(response, "Delete this holiday for 2 team members?")
        self.assertRedirects(self.client.post(edit_url, {
            "version": response.context["version"], "action": "save", "start": "04/13/2027",
            "holiday_name": "Rescheduled holiday", "is_paid": "true", "workers": [self.first.pk, self.admin.pk],
        }), self.list_url)

        keep.refresh_from_db()
        self.assertEqual((keep.date, keep.holiday_name, keep.is_paid), (date(2027, 4, 13), "Rescheduled holiday", True))
        self.assertFalse(Day.objects.filter(pk=remove.pk).exists())
        self.assertTrue(Day.objects.filter(worker=self.admin, date=keep.date, holiday_name=keep.holiday_name).exists())
        self.assertEqual(Day.objects.get(pk=unrelated.pk).date, self.holiday_date)

    def test_moving_a_holiday_with_mixed_pto_preserves_each_members_pay_status(self):
        paid, unpaid = self.holiday(self.first), self.holiday(self.second)
        Day.objects.filter(pk=paid.pk).update(is_paid=True)
        Day.objects.filter(pk=unpaid.pk).update(is_paid=False)
        self.assertContains(self.client.get(self.list_url), "2 team members", count=1)
        edit_url = reverse("edit_holiday", args=[paid.pk])
        page = self.client.get(edit_url)
        self.assertEqual(page.context["form"]["is_paid"].value(), "keep")
        self.assertRedirects(self.client.post(edit_url, {
            "version": page.context["version"], "action": "save", "start": "04/13/2027",
            "holiday_name": "Spring holiday", "is_paid": "keep",
            "workers": [self.first.pk, self.second.pk, self.admin.pk],
        }), self.list_url)
        moved = Day.objects.filter(date=date(2027, 4, 13), kind="holiday")
        self.assertEqual(dict(moved.values_list("worker_id", "is_paid")), {
            self.first.pk: True, self.second.pk: False, self.admin.pk: True,
        })

    def test_member_edit_and_delete_leave_other_members_in_place(self):
        chosen = self.holiday(self.first)
        other = self.holiday(self.second)
        url = reverse("edit_holiday", args=[chosen.pk], query={"member": "1"})
        page = self.client.get(url)
        self.assertContains(page, 'aria-haspopup="dialog">Delete day</a>')
        self.assertContains(page, "Are you sure you want to delete this day?")
        self.assertContains(page, "First · 04/12/2027 · Spring holiday")
        version = page.context["version"]
        self.assertRedirects(self.client.post(url, {
            "version": version, "action": "save", "start": "04/13/2027",
            "holiday_name": "Individual holiday", "is_paid": "", "workers": [self.admin.pk],
        }), self.list_url)
        chosen.refresh_from_db()
        self.assertEqual(chosen.worker_id, self.first.pk)
        self.assertEqual(chosen.date, date(2027, 4, 13))
        self.assertIsNone(chosen.is_paid)

        version = self.client.get(url).context["version"]
        self.assertRedirects(self.client.post(url, {"version": version, "action": "delete"}), self.list_url)
        self.assertFalse(Day.objects.filter(pk=chosen.pk).exists())
        self.assertEqual(Day.objects.get(pk=other.pk).date, self.holiday_date)

    def test_conflict_and_stale_delete_leave_existing_days_in_place(self):
        first, second = self.holiday(self.first), self.holiday(self.second)
        conflict = Day.objects.create(worker=self.first, date=date(2027, 4, 13), kind="sick")
        edit_url = reverse("edit_holiday", args=[first.pk])
        original = self.client.get(edit_url).context["version"]
        response = self.client.post(edit_url, {
            "version": original, "action": "save", "start": "04/13/2027", "workers": [self.first.pk],
        })
        self.assertContains(response, "The holiday was not changed.")
        self.assertEqual(Day.objects.filter(pk__in=[first.pk, second.pk], date=self.holiday_date).count(), 2)

        self.holiday(self.admin)
        response = self.client.post(edit_url, {"version": original, "action": "delete"}, follow=True)
        self.assertContains(response, "This holiday changed.")
        self.assertEqual(Day.objects.filter(kind="holiday").count(), 3)
        refreshed = self.client.get(edit_url).context["version"]
        self.assertRedirects(self.client.post(edit_url, {"version": refreshed, "action": "delete"}), self.list_url)
        self.assertEqual(list(Day.objects.values_list("pk", flat=True)), [conflict.pk])

    def test_bulk_add_assigns_each_date_to_all_approved_active_members(self):
        url = reverse("add_holidays", args=[2027])
        self.assertContains(self.client.get(self.list_url), f'href="{url}"')
        form = self.client.get(url).context["form"]
        self.assertEqual(form["year"].value(), 2027)
        self.assertTrue(form["is_paid"].value())
        User.objects.create_user("archived", is_active=False)
        PendingRegistration.objects.create(user=User.objects.create_user("awaiting-approval"))
        new_year = date(2027, 1, 1)
        existing = Day.objects.create(
            worker=self.first, date=new_year, kind="holiday", holiday_name="New Year's Day", is_paid=False,
        )
        payload = {
            "year": 2027, "holidays": " 01/01/2027, New Year's Day\n\n2027-12-24\tChristmas Eve, company holiday ",
            "scope": "all",
        }
        self.assertRedirects(self.client.post(url, payload), self.list_url)

        dates = {new_year: "New Year's Day", date(2027, 12, 24): "Christmas Eve, company holiday"}
        holidays = Day.objects.filter(kind="holiday", source__isnull=True)
        self.assertEqual(set(holidays.values_list("worker_id", "date", "holiday_name")), {
            (member.pk, day, title) for member in (self.admin, self.first, self.second) for day, title in dates.items()
        })
        self.assertFalse(Day.objects.get(pk=existing.pk).is_paid)
        self.assertTrue(all(holidays.exclude(pk=existing.pk).values_list("is_paid", flat=True)))
        self.assertFalse(LeaveRequest.objects.exists())

        repeated = self.client.post(url, payload, follow=True)
        self.assertContains(repeated, "These holidays are already assigned to all active team members.")
        self.assertEqual(holidays.count(), 6)

    def test_bulk_add_requires_a_recipient_choice_and_uses_only_selected_members(self):
        url = reverse("add_holidays", args=[2027])
        archived = User.objects.create_user("archived", is_active=False)
        pending = User.objects.create_user("pending")
        PendingRegistration.objects.create(user=pending)
        occupied = Day.objects.create(worker=self.second, date=self.holiday_date, kind="sick")
        payload = {"year": 2027, "holidays": f"{self.holiday_date.isoformat()}, Spring holiday\n2027-12-24, Christmas Eve"}
        form_page = self.client.get(url)
        self.assertEqual(form_page.context["form"]["scope"].value(), "selected")
        self.assertNotContains(form_page, "pending (pending)")
        self.assertNotContains(form_page, "archived (archived)")
        self.assertIn("scope", self.client.post(url, payload).context["form"].errors)
        self.assertContains(self.client.post(url, {**payload, "scope": "selected"}),
                            "Select at least one team member.")
        for invalid in (archived, pending):
            result = self.client.post(url, {**payload, "scope": "selected", "workers": [self.first.pk, invalid.pk]})
            self.assertIn("workers", result.context["form"].errors)
            self.assertEqual(Day.objects.count(), 1)

        selected = {**payload, "scope": "selected", "workers": [self.first.pk]}
        self.assertRedirects(self.client.post(url, selected), self.list_url)
        self.assertEqual(set(Day.objects.filter(kind="holiday").values_list("worker_id", "date")),
                         {(self.first.pk, self.holiday_date), (self.first.pk, date(2027, 12, 24))})
        self.assertTrue(Day.objects.filter(pk=occupied.pk, kind="sick").exists())
        self.assertContains(self.client.post(url, selected, follow=True),
                            "These holidays are already assigned to the selected team members.")

    def test_bulk_add_checks_all_rows_and_administrator_access(self):
        url = reverse("add_holidays", args=[2027])
        for line, message in (
            ("2028-01-01, New Year's Day", "Enter a date in 2027 on line 2."),
            ("2027-02-30, Bad date", "Enter a valid date on line 2."),
            ("2027-01-01, Duplicate", "The date on line 2 appears twice."),
        ):
            with self.subTest(line=line):
                result = self.client.post(url, {"year": 2027, "holidays": f"2027-01-01\n{line}", "scope": "all"})
                self.assertContains(result, message)
                self.assertFalse(Day.objects.exists())

        self.client.force_login(self.first)
        self.assertEqual(self.client.get(url).status_code, 403)
        self.assertEqual(self.client.post(url, {"year": 2027, "holidays": "2027-01-01"}).status_code, 403)
        self.assertFalse(Day.objects.exists())

    def test_bulk_add_reports_conflicts_without_creating_partial_holidays(self):
        occupied = Day.objects.create(worker=self.first, date=self.holiday_date, kind="sick")
        url = reverse("add_holidays", args=[2027])
        result = self.client.post(url, {
            "year": 2027, "holidays": f"2027-01-01, New Year's Day\n{self.holiday_date.isoformat()}, Company Holiday",
            "scope": "all",
        })
        self.assertContains(result, f"First already has a different entry on {self.holiday_date.isoformat()}.")
        self.assertEqual(list(Day.objects.values_list("pk", flat=True)), [occupied.pk])

    def test_bulk_add_accepts_the_administrators_date_format(self):
        DatePreference.objects.create(user=self.admin, style="eu")
        url = reverse("add_holidays", args=[2027])
        self.assertRedirects(self.client.post(url, {
            "year": 2027, "holidays": "31.12.2027., Year-end holiday", "scope": "all", "is_paid": "false",
        }), self.list_url)
        self.assertEqual(list(Day.objects.values_list("date", "is_paid")), [(date(2027, 12, 31), False)] * 3)
