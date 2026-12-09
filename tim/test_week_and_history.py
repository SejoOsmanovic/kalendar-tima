from datetime import date
from unittest.mock import patch

from django.contrib.auth.models import User
from django.test import TestCase
from django.urls import reverse

from .models import AdminChange, AnnualAllowance, Day, JobRole, MemberRole


class WeekOverviewTests(TestCase):
    @patch("tim.views.timezone.localdate", return_value=date(2026, 12, 31))
    def test_current_week_spans_years_independently_of_selected_month_and_uses_role_filter(self, today):
        editor_role = JobRole.objects.get(name="Video Editor")
        buyer_role = JobRole.objects.get(name="Media Buyer")
        editor = User.objects.create_user("editor")
        buyer = User.objects.create_user("buyer")
        MemberRole.objects.create(user=editor, role=editor_role)
        MemberRole.objects.create(user=buyer, role=buyer_role)
        Day.objects.create(worker=editor, date=today.return_value, kind="free")
        Day.objects.create(worker=buyer, date=date(2027, 1, 1), kind="sick")
        for worker in (editor, buyer):
            Day.objects.create(worker=worker, date=date(2027, 1, 2), kind="holiday", holiday_name="Winter holiday")
        Day.objects.create(worker=editor, date=date(2027, 1, 4), kind="free")

        self.client.force_login(editor)
        page = self.client.get(reverse("calendar"), {"dan": "2026-11-04"})
        self.assertContains(page, "Who's out this week")
        self.assertContains(page, "Friday · 01/01/2027")
        self.assertEqual(page.context["week_start"], date(2026, 12, 28))
        self.assertEqual(page.context["week_end"], date(2027, 1, 3))
        self.assertEqual([row.worker_id for row in page.context["today_absences"]], [editor.pk])
        self.assertEqual(page.context["week_holidays"], [(date(2027, 1, 2), "Winter holiday", 2)])
        self.assertNotContains(page, "01/04/2027")

        filtered = self.client.get(reverse("calendar"), {"dan": "2026-11-04", "rola": editor_role.pk})
        self.assertNotContains(filtered, "Friday · 01/01/2027")
        self.assertEqual(filtered.context["week_holidays"], [(date(2027, 1, 2), "Winter holiday", 1)])


class ChangeHistoryTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.admin = User.objects.create_user("owner", first_name="Morgan", is_staff=True)
        cls.worker = User.objects.create_user("employee", first_name="Taylor")

    def setUp(self):
        self.client.force_login(self.admin)

    def test_allowance_history_uses_previous_value_and_is_only_visible_to_full_admins(self):
        AnnualAllowance.objects.create(worker=self.worker, year=2027, days_off=5, sick_days=7, holidays=2)
        url = reverse("member_balance", args=[self.worker.pk], query={"year": 2027})
        self.client.post(url, {"year": 2027, "category": "days_off", "days_off": 8})
        self.client.post(url, {"year": 2027, "category": "days_off", "days_off": 8})

        change = AdminChange.objects.get()
        self.assertEqual((change.before["Days off"], change.after["Days off"]), (5, 8))
        self.assertEqual(change.after["Sick days"], 7)
        history = reverse("change_history")
        self.assertContains(self.client.get(reverse("team")), f'href="{history}"')
        page = self.client.get(history)
        self.assertContains(page, "Morgan (owner)")
        self.assertContains(page, "Taylor · 2027")
        self.assertContains(page, "<td>8</td>", html=True)

        JobRole.objects.first().approvers.add(self.worker)
        self.client.force_login(self.worker)
        self.assertEqual(self.client.get(history).status_code, 403)

    def test_holiday_history_tracks_pto_change_date_move_deletion_and_conflict(self):
        holiday = Day.objects.create(worker=self.worker, date=date(2027, 4, 12), kind="holiday",
                                     holiday_name="Spring holiday", is_paid=False)
        url = reverse("edit_holiday", args=[holiday.pk])
        conflict = Day.objects.create(worker=self.worker, date=date(2027, 4, 13), kind="free")
        payload = {"version": self.client.get(url).context["version"], "action": "save", "start": "04/13/2027",
                   "holiday_name": "Spring holiday", "workers": [self.worker.pk], "is_paid": "true"}
        failed = self.client.post(url, payload)
        self.assertContains(failed, "The holiday was not changed.")
        self.assertFalse(AdminChange.objects.exists())

        conflict.delete()
        self.assertEqual(self.client.post(url, payload).status_code, 302)
        change = AdminChange.objects.get(action="Holiday edited")
        self.assertEqual((change.before["Date"], change.after["Date"]), ("2027-04-12", "2027-04-13"))
        self.assertEqual((change.before["Pay status"], change.after["Pay status"]), ("Unpaid", "PTO (paid)"))
        page = self.client.get(reverse("change_history"))
        self.assertContains(page, "04/12/2027")
        self.assertContains(page, "04/13/2027")

        self.client.post(url, {"version": self.client.get(url).context["version"], "action": "delete"})
        removed = AdminChange.objects.get(action="Holiday deleted")
        self.assertEqual(removed.before, change.after)
        self.assertEqual(removed.after, {})
