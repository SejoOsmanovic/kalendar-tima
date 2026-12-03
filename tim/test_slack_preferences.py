import re
from datetime import timedelta
from unittest.mock import patch

from django.contrib.auth.models import User
from django.test import Client, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from .models import JobRole, SlackLinkChallenge, SlackSubscription
from .slack_preferences import MAX_ATTEMPTS


@override_settings(SLACK_BOT_TOKEN="xoxb-test", SLACK_REMINDER_KEY="test-only")
class SlackPreferencesTests(TestCase):
    def setUp(self):
        self.lead = User.objects.create_user("team-lead")
        JobRole.objects.get(name="Video Editor").approvers.add(self.lead)
        self.url = reverse("slack_preferences")
        self.send = self.enterContext(patch("tim.slack_preferences.send_dm"))
        self.client.force_login(self.lead)

    def test_verified_connection_and_pause(self):
        self.assertContains(self.client.get(self.url), "<strong>Video Editor</strong>", html=True)
        response = self.client.post(self.url, {"action": "send_code", "member_id": "ULEAD1"})
        self.assertRedirects(response, self.url)
        self.assertFalse(SlackSubscription.objects.exists())
        message = self.send.call_args.args[0]
        self.assertEqual(self.send.call_args.kwargs["recipient"], "ULEAD1")
        code = re.search(r"code is ([0-9]{8})", message)[1]
        self.assertNotIn(code, SlackLinkChallenge.objects.get(user=self.lead).code_digest)
        self.client.post(self.url, {"action": "send_code", "member_id": "ULEAD1"})
        self.send.assert_called_once()

        self.assertRedirects(self.client.post(self.url, {"action": "verify_code", "code": code}), self.url)
        subscription = SlackSubscription.objects.get(user=self.lead)
        self.assertEqual(subscription.member_id, "ULEAD1")
        self.assertTrue(subscription.enabled)
        self.assertFalse(subscription.team_overview)
        self.assertFalse(SlackLinkChallenge.objects.exists())
        self.client.post(self.url, {"action": "disable"})
        subscription.refresh_from_db()
        self.assertFalse(subscription.enabled)

    @override_settings(SLACK_RECIPIENT_ID="UMAIN1")
    def test_main_administrator_reminders_stay_on(self):
        administrator = User.objects.create_user("main-admin", is_staff=True)
        subscription = SlackSubscription.objects.create(user=administrator, member_id="UMAIN1")
        self.client.force_login(administrator)
        page = self.client.get(self.url)
        self.assertContains(page, "Slack reminders stay on for the main administrator.")
        self.assertNotContains(page, "Pause reminders")
        self.assertRedirects(self.client.post(self.url, {"action": "disable"}), self.url)
        subscription.refresh_from_db()
        self.assertTrue(subscription.enabled)

    def test_a_code_cannot_be_reused_from_another_account_or_after_attempt_limit(self):
        self.client.post(self.url, {"action": "send_code", "member_id": "ULEAD1"})
        code = re.search(r"code is ([0-9]{8})", self.send.call_args.args[0])[1]
        another_admin = User.objects.create_user("another-admin", is_staff=True)
        self.client.force_login(another_admin)
        self.assertContains(self.client.post(self.url, {"action": "verify_code", "code": code}), "Request a new")
        self.client.force_login(self.lead)
        wrong_code = "00000000" if code != "00000000" else "11111111"
        for _ in range(MAX_ATTEMPTS):
            self.client.post(self.url, {"action": "verify_code", "code": wrong_code})
        self.client.post(self.url, {"action": "verify_code", "code": code})
        self.assertFalse(SlackSubscription.objects.exists())

    def test_connection_requires_csrf(self):
        protected = Client(enforce_csrf_checks=True)
        protected.force_login(self.lead)
        self.assertEqual(protected.post(self.url, {"action": "send_code", "member_id": "ULEAD1"}).status_code, 403)
        self.send.assert_not_called()

    def test_registered_member_can_connect_after_access_is_approved(self):
        self.client.logout()
        role = JobRole.objects.get(name="Media Buyer")
        registered = self.client.post(reverse("register"), {
            "name": "Test teammate",
            "email": "teammate@example.test",
            "password": "a-test-only-password",
            "job_role": role.pk,
        }, follow=True)
        self.assertContains(registered, "You can then connect Slack from My preferences.")
        member = User.objects.get(email="teammate@example.test")
        self.assertFalse(member.is_active)
        self.client.force_login(member)
        self.assertEqual(self.client.post(self.url, {"action": "send_code", "member_id": "UTEAM1"}).status_code, 302)
        self.send.assert_not_called()

        admin = User.objects.create_user("owner", is_staff=True)
        self.client.force_login(admin)
        self.client.post(reverse("approve_member", args=[member.pk]))
        member.refresh_from_db()
        self.assertTrue(member.is_active)
        self.client.force_login(member)
        self.assertContains(self.client.get(reverse("preferences")), "Manage Slack reminders")
        self.client.post(self.url, {"action": "send_code", "member_id": "UTEAM1"})
        code = re.search(r"code is ([0-9]{8})", self.send.call_args.args[0])[1]
        self.assertRedirects(self.client.post(self.url, {"action": "verify_code", "code": code}), self.url)
        self.assertTrue(SlackSubscription.objects.get(user=member).team_overview)

    def test_expired_code_cannot_link(self):
        self.client.post(self.url, {"action": "send_code", "member_id": "ULEAD1"})
        code = re.search(r"code is ([0-9]{8})", self.send.call_args.args[0])[1]
        SlackLinkChallenge.objects.filter(user=self.lead).update(sent_at=timezone.now() - timedelta(minutes=11))
        self.client.post(self.url, {"action": "verify_code", "code": code})
        self.assertFalse(SlackSubscription.objects.exists())
