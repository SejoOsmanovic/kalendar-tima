from datetime import date

from django.contrib.auth.models import User
from django.test import TestCase
from django.urls import reverse

from .models import Day, EntryKindColor, EntryType, JobRole, LeaveRequest, MemberRole


class RenameSettingsTests(TestCase):
    def setUp(self):
        self.owner = User.objects.create_user("owner", is_staff=True)
        self.member = User.objects.create_user("member")
        self.client.force_login(self.owner)

    def test_role_rename_keeps_assignments_and_rejects_duplicate_names(self):
        role = JobRole.objects.get(name="Media Buyer")
        assignment = MemberRole.objects.create(user=self.member, role=role)
        role.approvers.add(self.member)
        url = reverse("role_color", args=[role.pk])

        self.client.post(url, {"name": "Paid Media", "color": "teal"})
        role.refresh_from_db()
        assignment.refresh_from_db()
        self.assertEqual((role.name, role.color, assignment.role_id), ("Paid Media", "teal", role.pk))
        self.assertTrue(role.approvers.filter(pk=self.member.pk).exists())
        response = self.client.post(url, {"name": "video editor", "color": "pink"}, follow=True)
        self.assertContains(response, "A role with this name already exists.")
        role.refresh_from_db()
        self.assertEqual((role.name, role.color), ("Paid Media", "teal"))

    def test_renamed_labels_are_used_for_existing_days_and_requests(self):
        chosen_date = date(2026, 12, 10)
        custom = EntryType.objects.create(name="Training", color="teal")
        legacy_sick = EntryType.objects.create(name="Sick days", color="pink")
        Day.objects.create(worker=self.member, kind="vacation", date=chosen_date)
        Day.objects.create(worker=self.member, kind="custom", date=date(2026, 12, 11), entry_type=custom)
        Day.objects.create(worker=self.member, kind="sick", date=date(2026, 12, 14), entry_type=legacy_sick)
        item = LeaveRequest.objects.create(worker=self.member, kind="free", start=chosen_date, end=chosen_date)

        self.client.post(reverse("builtin_type_color", args=["free"]), {"name": "Personal days", "color": "blue"})
        self.client.post(reverse("builtin_type_color", args=["sick"]), {"name": "Medical leave", "color": "pink"})
        self.client.post(reverse("type_color", args=[custom.pk]), {"name": "Workshop", "color": "green"})
        calendar = self.client.get(reverse("calendar", query={"dan": str(chosen_date)}))
        self.assertIn(("free", "Personal days"), calendar.context["legend"])
        self.assertIn(("custom role-pink", "Medical leave"), calendar.context["legend"])
        self.assertIn(("custom role-green", "Workshop"), calendar.context["legend"])
        self.assertEqual(calendar.context["rows"][0].display_label, "Personal days")
        self.assertContains(self.client.get(reverse("queue")), "Personal days")
        self.assertContains(self.client.get(reverse("entry")), '<option value="sick">Medical leave</option>')
        item.refresh_from_db()
        self.assertEqual(item.kind, "free")

        self.client.force_login(self.member)
        self.assertContains(self.client.get(reverse("ask")), '<option value="sick">Medical leave</option>')
        self.assertContains(self.client.get(reverse("mine")), "Personal days")
        self.assertContains(self.client.get(reverse("my_balance", query={"year": 2026})), "Personal days")

    def test_label_names_cannot_conflict_and_setting_link_is_admin_only(self):
        custom = EntryType.objects.create(name="Training", color="teal")
        url = reverse("builtin_type_color", args=["holiday"])
        response = self.client.post(url, {"name": "training", "color": "blue"}, follow=True)
        self.assertContains(response, "An entry type with this name already exists.")
        self.assertFalse(EntryKindColor.objects.filter(kind="holiday").exists())
        self.client.post(url, {"name": "Public holidays", "color": "amber"})
        self.client.post(reverse("type_color", args=[custom.pk]), {"name": "PUBLIC HOLIDAYS", "color": "green"})
        custom.refresh_from_db()
        self.assertEqual((custom.name, custom.color), ("Training", "teal"))

        calendar = self.client.get(reverse("calendar"))
        self.assertContains(calendar, 'class="settings-link light" href="/settings/" aria-label="Settings"')
        self.client.force_login(self.member)
        self.assertNotContains(self.client.get(reverse("calendar")), 'class="settings-link light"')
        self.assertEqual(self.client.post(url, {"name": "Closed", "color": "teal"}).status_code, 403)
