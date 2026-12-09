from datetime import date
from unittest.mock import patch

from django.contrib.auth.models import User
from django.test import TestCase, override_settings
from django.urls import reverse

from .models import AdminChange, Day, JobRole, LeaveRequest, MemberRole, SlackRequestNotice, SlackSubscription
from .slack_reminders import SlackDeliveryError, deliver_request_notices


@override_settings(SLACK_BOT_TOKEN="test-bot", SLACK_REMINDER_KEY="test-key", SLACK_RECIPIENT_ID="UPRIMARY")
class RequestNoticeTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.worker = User.objects.create_user("employee", first_name="Taylor")
        cls.admin = User.objects.create_user("owner", is_staff=True)
        cls.editor_lead = User.objects.create_user("editor-lead")
        buyer_lead = User.objects.create_user("buyer-lead")
        editor = JobRole.objects.get(name="Video Editor")
        buyer = JobRole.objects.get(name="Media Buyer")
        editor.approvers.add(cls.editor_lead, cls.worker)
        buyer.approvers.add(buyer_lead)
        MemberRole.objects.create(user=cls.worker, role=editor)
        SlackSubscription.objects.bulk_create([
            SlackSubscription(user=cls.worker, member_id="UEMPLOYEE"),
            SlackSubscription(user=cls.admin, member_id="UADMIN"),
            SlackSubscription(user=cls.editor_lead, member_id="UEDITOR"),
            SlackSubscription(user=buyer_lead, member_id="UBUYER"),
        ])

    def setUp(self):
        self.send_dm = self.enterContext(patch("tim.slack_reminders.send_dm"))
        self.start_delivery = self.enterContext(patch("tim.slack_reminders.request_notice_worker.submit"))

    def submit_request(self, start="12/17/2026"):
        self.client.force_login(self.worker)
        with self.captureOnCommitCallbacks(execute=True):
            self.assertRedirects(self.client.post(reverse("ask"), {
                "kind": "free", "start": start, "note": "Private reason",
            }), reverse("mine"))
        return LeaveRequest.objects.latest("pk")

    def test_submission_targets_only_authorized_reviewers_and_sends_once(self):
        item = self.submit_request()
        self.start_delivery.assert_called_once()
        self.send_dm.assert_not_called()
        self.assertTrue(deliver_request_notices("https://tracker.example/", request_id=item.pk))
        self.assertTrue(deliver_request_notices("https://tracker.example/"))

        calls = self.send_dm.call_args_list
        self.assertCountEqual([call.kwargs["recipient"] for call in calls], ["UADMIN", "UEDITOR", "UPRIMARY"])
        self.assertIn("New time-off request from Taylor", calls[0].args[0])
        self.assertIn(f"https://tracker.example/zahtjevi/#request-{item.pk}", calls[0].args[0])
        self.assertNotIn("Private reason", calls[0].args[0])

    def test_decisions_go_to_the_employee_and_skip_stale_pending_alerts(self):
        approved = self.submit_request()
        declined = self.submit_request("12/18/2026")
        self.client.force_login(self.editor_lead)
        for item, choice in ((approved, "approved"), (declined, "rejected")):
            url = reverse("decide", args=[item.pk])
            data = {"choice": choice, "is_paid": "on", "comment": "Private comment", "revision": 0}
            self.assertRedirects(self.client.post(url, data), reverse("queue"))
            self.client.post(url, data)
        self.assertTrue(deliver_request_notices("https://tracker.example/"))

        self.assertEqual(self.send_dm.call_count, 2)
        for call, item, decision in zip(self.send_dm.call_args_list, (approved, declined), ("approved", "declined")):
            self.assertEqual(call.kwargs["recipient"], "UEMPLOYEE")
            self.assertIn(f"Your time-off request was {decision}", call.args[0])
            self.assertIn(f"https://tracker.example/moji/#request-{item.pk}", call.args[0])
            self.assertNotIn("Private comment", call.args[0])

    def test_retry_delivers_only_failed_notices_to_still_eligible_recipients(self):
        item = self.submit_request()
        self.send_dm.side_effect = [None, SlackDeliveryError("temporary failure"), SlackDeliveryError("temporary failure")]
        with self.assertLogs("tim.slack_reminders", level="WARNING"):
            self.assertFalse(deliver_request_notices("https://tracker.example/"))
        self.assertEqual(SlackRequestNotice.objects.filter(request=item, completed_at__isnull=True).count(), 2)
        self.editor_lead.approval_roles.clear()
        self.send_dm.reset_mock(side_effect=True)
        response = self.client.post(reverse("slack_reminder"), headers={"Authorization": "Bearer test-key"})
        self.assertEqual(response.status_code, 204)
        self.send_dm.assert_called_once()
        self.assertEqual(self.send_dm.call_args.kwargs["recipient"], "UPRIMARY")

    def test_failed_approval_leaves_no_decision_notice_and_paused_user_gets_no_decision_dm(self):
        item = self.submit_request()
        self.client.force_login(self.admin)
        conflict = Day.objects.create(worker=self.worker, date=date(2026, 12, 17), kind="sick")
        url = reverse("decide", args=[item.pk])
        self.client.post(url, {"choice": "approved", "revision": 0})
        self.assertFalse(SlackRequestNotice.objects.filter(request=item, status="approved").exists())
        item.refresh_from_db()
        self.assertEqual(item.status, "pending")

        conflict.delete()
        SlackSubscription.objects.filter(user=self.worker).update(enabled=False)
        self.client.post(url, {"choice": "approved", "revision": 0})
        self.assertFalse(SlackRequestNotice.objects.filter(request=item, status="approved").exists())
        item.refresh_from_db()
        self.assertEqual(item.status, "approved")

    def test_slack_request_test_sends_two_labeled_dms_and_uses_the_admins_approval(self):
        self.client.force_login(self.admin)
        test_url = reverse("send_member_slack_test", args=[self.worker.pk])
        for _ in range(2):
            self.assertEqual(self.client.post(test_url, {"send_to": "request_flow"}).status_code, 302)
        item = LeaveRequest.objects.get(slack_test_started_by=self.admin)
        decide_url = reverse("decide", args=[item.pk])
        approval = {"choice": "approved", "revision": 0}
        self.assertEqual(list(SlackRequestNotice.objects.values_list("recipient_id", flat=True)), ["UPRIMARY"])
        self.client.post(decide_url, approval)
        item.refresh_from_db()
        self.assertEqual(item.status, "pending")

        self.assertTrue(deliver_request_notices("https://tracker.example/"))
        self.send_dm.assert_called_once()
        self.assertIn("TEST · Sample time-off request for Taylor", self.send_dm.call_args.args[0])
        self.assertContains(self.client.get(reverse("queue")), "Approve test request")
        self.assertContains(self.client.get(reverse("queue")), "Sent to Slack")

        self.client.force_login(self.editor_lead)
        self.assertEqual(self.client.post(decide_url, approval).status_code, 404)
        self.client.force_login(self.worker)
        self.assertNotContains(self.client.get(reverse("mine")), "SLACK TEST")

        self.client.force_login(self.admin)
        self.assertEqual(self.client.post(decide_url, approval).status_code, 302)
        self.assertTrue(deliver_request_notices("https://tracker.example/"))
        self.assertEqual(self.send_dm.call_count, 2)
        self.assertEqual(self.send_dm.call_args.kwargs["recipient"], "UEMPLOYEE")
        self.assertIn("TEST · Your sample time-off request was approved", self.send_dm.call_args.args[0])
        self.assertContains(self.client.get(reverse("queue")), "Sent to Slack", count=2)
        self.assertFalse(Day.objects.exists())
        self.assertFalse(AdminChange.objects.exists())

    def test_slack_request_test_requires_full_admin_and_enabled_member(self):
        endpoint = reverse("send_member_slack_test", args=[self.worker.pk])
        self.client.force_login(self.editor_lead)
        self.assertEqual(self.client.post(endpoint, {"send_to": "request_flow"}).status_code, 403)

        self.client.force_login(self.admin)
        SlackSubscription.objects.filter(user=self.worker).update(enabled=False)
        self.assertEqual(self.client.post(endpoint, {"send_to": "request_flow"}).status_code, 404)
        self.assertFalse(LeaveRequest.objects.exists())
