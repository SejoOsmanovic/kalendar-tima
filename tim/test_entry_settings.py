from datetime import date

from django.contrib.auth.models import User
from django.test import TestCase
from django.urls import reverse

from .models import Day, EntryKindColor, EntryType, JobRole, LeaveRequest, MemberRole


class AdminSettingsTests(TestCase):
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

    def test_only_full_admin_can_delete_unused_roles_and_labels(self):
        role = JobRole.objects.create(name="Temporary role", color="green")
        label = EntryType.objects.create(name="Temporary label")
        JobRole.objects.get(name="Video Editor").approvers.add(self.member)
        role_url = reverse("delete_role", args=[role.pk])
        label_url = reverse("entry_type_availability", args=[label.pk])

        page = self.client.get(reverse("admin_settings"))
        self.assertContains(page, 'aria-label="Delete job role Temporary role"')
        self.assertContains(page, 'aria-label="Delete label Temporary label"')
        self.assertEqual(self.client.get(role_url).status_code, 405)
        self.assertEqual(self.client.get(label_url).status_code, 405)

        self.client.force_login(self.member)
        self.assertEqual(self.client.post(role_url).status_code, 403)
        self.assertEqual(self.client.post(label_url, {"action": "delete"}).status_code, 403)
        self.assertTrue(JobRole.objects.filter(pk=role.pk).exists())
        self.assertTrue(EntryType.objects.filter(pk=label.pk).exists())

        self.client.force_login(self.owner)
        self.assertContains(self.client.post(role_url, follow=True), "Temporary role deleted.")
        self.assertContains(self.client.post(label_url, {"action": "delete"}, follow=True), "Temporary label deleted.")
        self.assertFalse(JobRole.objects.filter(pk=role.pk).exists())
        self.assertFalse(EntryType.objects.filter(pk=label.pk).exists())

    def test_role_deletion_preserves_member_assignments_and_approval_permissions(self):
        assigned = JobRole.objects.get(name="Video Editor")
        managed = JobRole.objects.get(name="Media Buyer")
        assignment = MemberRole.objects.create(user=self.member, role=assigned)
        managed.approvers.add(self.member)

        page = self.client.get(reverse("admin_settings"))
        self.assertNotContains(page, 'aria-label="Delete job role Video Editor"')
        self.assertNotContains(page, 'aria-label="Delete job role Media Buyer"')
        self.assertContains(self.client.post(reverse("delete_role", args=[assigned.pk]), follow=True),
                            "Reassign the members using this role before deleting it.")
        self.assertContains(self.client.post(reverse("delete_role", args=[managed.pk]), follow=True),
                            "Remove approval permissions for this role before deleting it.")
        assignment.refresh_from_db()
        self.assertEqual(assignment.role_id, assigned.pk)
        self.assertTrue(managed.approvers.filter(pk=self.member.pk).exists())

    def test_archived_custom_label_remains_on_existing_entries_and_can_be_restored(self):
        label = EntryType.objects.create(name="Training")
        day = Day.objects.create(worker=self.member, kind="custom", date=date(2026, 12, 10), entry_type=label)
        url = reverse("entry_type_availability", args=[label.pk])
        choice = f'<option value="custom-{label.pk}">Training</option>'
        self.assertContains(self.client.post(url, {"action": "delete"}, follow=True), 'aria-label="Archive label Training"')
        response = self.client.post(url, {"action": "archive"}, follow=True)
        self.assertContains(response, 'aria-label="Restore label Training"')
        self.assertNotContains(self.client.get(reverse("entry")), choice)
        invalid = self.client.post(reverse("entry"), {
            "kind": f"custom-{label.pk}", "start": "12/11/2026", "scope": "all",
        })
        self.assertIn("kind", invalid.context["form"].errors)
        self.assertEqual(Day.objects.count(), 1)

        calendar = self.client.get(reverse("calendar", query={"dan": day.date.isoformat()}))
        self.assertEqual(calendar.context["rows"][0].entry_type_id, label.pk)
        self.assertEqual(calendar.context["rows"][0].display_label, "Training")
        self.assertNotIn((label.badge_class, "Training"), calendar.context["legend"])
        self.assertNotIn("Training", dict(calendar.context["quick_entry_options"]))

        self.client.post(url, {"action": "restore"})
        self.assertContains(self.client.get(reverse("entry")), choice)

    def test_archived_builtin_leave_type_preserves_pending_requests(self):
        day = date(2026, 12, 10)
        pending = LeaveRequest.objects.create(worker=self.member, kind="sick", start=day, end=day)
        url = reverse("builtin_label_availability", args=["sick"])
        self.client.post(url, {"action": "delete"})
        self.assertContains(self.client.get(reverse("entry")), '<option value="sick">Sick Day</option>')
        self.client.post(url, {"action": "archive"})
        self.assertNotContains(self.client.get(reverse("entry")), '<option value="sick">')
        self.client.post(reverse("decide", args=[pending.pk]), {"choice": "approved"})
        self.assertTrue(Day.objects.filter(source=pending, date=day, kind="sick").exists())

        self.client.force_login(self.member)
        result = self.client.post(reverse("ask"), {"kind": "sick", "start": "12/11/2026"})
        self.assertIn("kind", result.context["form"].errors)
        self.assertEqual(LeaveRequest.objects.count(), 1)
        self.assertContains(self.client.get(reverse("mine")), "Sick Day")

    def test_archived_holiday_disables_bulk_addition_but_keeps_existing_holiday_editable(self):
        day = Day.objects.create(worker=self.member, kind="holiday", date=date(2027, 1, 1), holiday_name="New Year")
        self.client.post(reverse("builtin_label_availability", args=["holiday"]), {"action": "archive"})
        holiday_list = reverse("holidays", query={"year": 2027})
        self.assertNotContains(self.client.get(holiday_list), "Add multiple holidays")
        response = self.client.post(reverse("add_holidays", args=[2027]), {"year": 2027, "holidays": "2027-12-24"})
        self.assertRedirects(response, holiday_list)
        self.assertEqual(Day.objects.count(), 1)
        self.assertContains(self.client.get(reverse("edit_holiday", args=[day.pk])), "New Year")
