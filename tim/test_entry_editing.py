from datetime import date

from django.contrib.auth.models import User
from django.test import TestCase
from django.urls import reverse

from .models import AdminChange, Day, JobRole, LeaveRequest, MemberRole


class CalendarEntryEditingTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.admin = User.objects.create_user("owner", is_staff=True)
        cls.approver = User.objects.create_user("role-lead")
        cls.worker = User.objects.create_user("member")
        role = JobRole.objects.get(name="Video Editor")
        role.approvers.add(cls.approver)
        MemberRole.objects.create(user=cls.worker, role=role)

    def test_calendar_edit_links_and_endpoints_require_full_admin(self):
        day = Day.objects.create(worker=self.worker, date=date(2026, 12, 11), kind="sick")
        holiday = Day.objects.create(worker=self.admin, date=day.date, kind="holiday")
        edit_url = reverse("edit_entry", args=[day.pk])
        calendar_url = reverse("calendar", query={"dan": day.date.isoformat()})

        self.client.force_login(self.admin)
        page = self.client.get(calendar_url)
        self.assertContains(page, 'aria-label="Edit calendar entry for member">Edit</a>')
        self.assertContains(page, 'aria-label="Edit holiday for owner">Edit</a>')
        self.assertContains(page, f'{reverse("edit_holiday", args=[holiday.pk])}?member=1')
        editor = self.client.get(edit_url)
        self.assertContains(editor, "Edit calendar entry")
        self.assertContains(editor, 'aria-label="Delete day" title="Delete day" aria-haspopup="dialog">×</a>')
        self.assertContains(editor, "Are you sure you want to delete this day?")

        for user in (self.worker, self.approver):
            self.client.force_login(user)
            self.assertNotContains(self.client.get(calendar_url), "Edit calendar entry for member")
            self.assertEqual(self.client.get(edit_url).status_code, 403)
            self.assertEqual(self.client.post(edit_url, {"is_paid": "true"}).status_code, 403)
            self.assertEqual(self.client.post(edit_url, {"action": "delete", "version": editor.context["version"]}).status_code, 403)
        self.assertTrue(Day.objects.filter(pk=day.pk).exists())

    def test_manual_edit_updates_date_and_pay_without_overwriting_a_conflict(self):
        self.client.force_login(self.admin)
        day = Day.objects.create(worker=self.worker, date=date(2026, 12, 11), kind="sick", is_paid=False)
        Day.objects.create(worker=self.worker, date=date(2026, 12, 14), kind="free")
        url = reverse("edit_entry", args=[day.pk], query={"osoba": self.worker.pk})
        version = self.client.get(url).context["version"]
        payload = {"version": version, "date": "12/14/2026", "is_paid": "true"}

        self.assertContains(self.client.post(url, payload), "This member already has an entry on that date.")
        day.refresh_from_db()
        self.assertEqual((day.date, day.is_paid), (date(2026, 12, 11), False))

        payload["date"] = "12/15/2026"
        calendar_url = reverse("calendar", query={"osoba": self.worker.pk, "dan": "2026-12-15"})
        self.assertRedirects(self.client.post(url, payload), calendar_url)
        day.refresh_from_db()
        self.assertEqual((day.date, day.is_paid, day.kind), (date(2026, 12, 15), True, "sick"))
        change = AdminChange.objects.get(action="Calendar entry edited")
        self.assertEqual((change.before["Pay status"], change.after["Pay status"]), ("Unpaid", "PTO (paid)"))
        self.assertContains(self.client.post(url, {**payload, "is_paid": "false"}, follow=True), "This entry changed.")
        day.refresh_from_db()
        self.assertTrue(day.is_paid)

    def test_editing_approved_day_preserves_other_days_and_summarizes_pay(self):
        self.client.force_login(self.admin)
        start, end = date(2026, 12, 10), date(2026, 12, 11)
        item = LeaveRequest.objects.create(
            worker=self.worker, kind="free", status="approved", start=start, end=end, is_paid=True,
        )
        first = Day.objects.create(worker=self.worker, kind="free", source=item, date=start, is_paid=True)
        last = Day.objects.create(worker=self.worker, kind="free", source=item, date=end, is_paid=True)
        url = reverse("edit_entry", args=[first.pk])
        page = self.client.get(url)
        self.assertTrue(page.context["form"].fields["date"].disabled)
        self.client.post(url, {"version": page.context["version"], "date": "12/12/2026", "is_paid": "false"})
        first.refresh_from_db()
        last.refresh_from_db()
        item.refresh_from_db()
        self.assertEqual((first.date, first.is_paid, last.is_paid), (start, False, True))
        self.assertEqual((item.status, item.start, item.end, item.is_paid), ("approved", start, end, None))
        self.assertContains(self.client.get(reverse("queue")), "Pay status varies by day")

        url = reverse("edit_entry", args=[last.pk])
        version = self.client.get(url).context["version"]
        self.client.post(url, {"version": version, "is_paid": "false"})
        item.refresh_from_db()
        self.assertIs(item.is_paid, False)
        self.client.force_login(self.worker)
        self.assertContains(self.client.get(reverse("mine")), "Unpaid")
        self.assertNotContains(self.client.get(reverse("mine")), "Pay status varies by day")

    def test_delete_manual_day_updates_balance_and_keeps_other_entries(self):
        self.client.force_login(self.admin)
        day = Day.objects.create(worker=self.worker, date=date(2026, 12, 11), kind="sick", is_paid=False)
        other = Day.objects.create(worker=self.admin, date=day.date, kind="sick")
        url = reverse("edit_entry", args=[day.pk], query={"osoba": self.worker.pk})
        calendar_url = reverse("calendar", query={"osoba": self.worker.pk, "dan": day.date.isoformat()})
        version = self.client.get(url).context["version"]

        self.assertRedirects(self.client.post(url, {"action": "delete", "version": "stale"}), calendar_url)
        self.assertTrue(Day.objects.filter(pk=day.pk).exists())
        self.assertRedirects(self.client.post(url, {"action": "delete", "version": version}), calendar_url)
        self.assertEqual(list(Day.objects.values_list("pk", flat=True)), [other.pk])
        change = AdminChange.objects.get(action="Calendar entry deleted")
        self.assertEqual(change.before["Date"], "2026-12-11")
        balance = reverse("member_balance", args=[self.worker.pk], query={"year": 2026})
        self.assertContains(self.client.get(balance), "<strong>0 days</strong>")

    def test_delete_approved_day_preserves_remaining_days_and_lists_the_removed_date(self):
        self.client.force_login(self.admin)
        start, removed, end = (date(2026, 12, day) for day in (9, 10, 11))
        item = LeaveRequest.objects.create(worker=self.worker, kind="free", status="approved", start=start, end=end)
        first, middle, last = [Day.objects.create(worker=self.worker, kind="free", source=item, date=day, is_paid=paid)
                               for day, paid in ((start, True), (removed, False), (end, True))]
        first_url = reverse("edit_entry", args=[first.pk])
        old_version = self.client.get(first_url).context["version"]
        url = reverse("edit_entry", args=[middle.pk])
        version = self.client.get(url).context["version"]
        self.client.post(url, {"action": "delete", "version": version})

        item.refresh_from_db()
        self.assertEqual((item.status, item.start, item.end, item.is_paid, item.revision),
                         ("approved", start, end, True, 1))
        self.assertEqual(list(item.day_set.order_by("date")), [first, last])
        self.assertContains(self.client.post(first_url, {"action": "delete", "version": old_version}, follow=True),
                            "This entry changed.")
        self.assertTrue(Day.objects.filter(pk=first.pk).exists())
        self.client.force_login(self.worker)
        self.assertContains(self.client.get(reverse("mine")), "Removed from calendar · 12/10/2026")

    def test_delete_last_scheduled_day_cancels_request_and_keeps_its_history(self):
        self.client.force_login(self.admin)
        date_off = date(2026, 12, 11)
        item = LeaveRequest.objects.create(worker=self.worker, kind="free", status="approved", start=date_off,
                                           end=date_off, is_paid=True, reviewer=self.admin)
        day = Day.objects.create(worker=self.worker, date=date_off, kind="free", source=item, is_paid=True)
        url = reverse("edit_entry", args=[day.pk])
        page = self.client.get(url)
        self.assertContains(page, "This will cancel the request because this is its last scheduled day.")
        self.client.post(url, {"action": "delete", "version": page.context["version"]})

        item.refresh_from_db()
        self.assertEqual((item.status, item.is_paid, item.revision), ("cancelled", None, 1))
        self.assertEqual(item.reviewer_id, self.admin.pk)
        self.assertFalse(item.day_set.exists())
        self.client.force_login(self.worker)
        page = self.client.get(reverse("mine"))
        self.assertContains(page, "<small>Cancelled</small>")
        self.assertNotContains(page, "Your request has been approved")
