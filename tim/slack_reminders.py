import logging
import re
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from html import escape
from urllib.parse import urljoin

import requests
from django.conf import settings
from django.db import connections, transaction
from django.db.models import Q
from django.http import HttpResponse
from django.urls import reverse
from django.utils import timezone
from django.utils.crypto import constant_time_compare
from django.utils.dateformat import format as format_date
from django.views.decorators.cache import never_cache
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST

from .entry_colors import entry_kind_names, leave_label
from .models import Day, LeaveRequest, SlackReminderDelivery, SlackRequestNotice, SlackSubscription

logger = logging.getLogger(__name__)
SLACK_MEMBER_ID_PATTERN = r"^[UW][A-Z0-9]{1,31}$"
request_notice_worker = ThreadPoolExecutor(max_workers=1, thread_name_prefix="slack-request-notices")

CROWDED_SAMPLE_NAMES = (
    "Ari Linden",
    "Casey Vale",
    "Dana Mercer",
    "Emery Reed",
    "Finley Wells",
    "Harper Bell",
    "Jules Rowan",
    "Kai Banks",
    "Mika Lane",
    "Noa Ellis",
    "Quinn Brooks",
    "Riley Hart",
)


class SlackDeliveryError(Exception):
    pass


def call_slack(method, payload):
    try:
        response = requests.post(
            f"https://slack.com/api/{method}",
            headers={"Authorization": f"Bearer {settings.SLACK_BOT_TOKEN}"},
            json=payload,
            timeout=(3, 6),
            allow_redirects=False,
        )
        response.raise_for_status()
        result = response.json()
    except (requests.RequestException, ValueError):
        raise SlackDeliveryError(f"{method} did not return a usable response") from None

    if not isinstance(result, dict):
        raise SlackDeliveryError(f"{method} returned an unexpected response")
    if result.get("ok") is not True:
        error = result.get("error")
        code = error if isinstance(error, str) and re.fullmatch(r"[a-z0-9_]{1,64}", error) else "unknown_error"
        raise SlackDeliveryError(f"{method} returned {code}")
    return result


def send_dm(message, *, recipient):
    result = call_slack("conversations.open", {"users": recipient, "return_im": True})
    channel = result.get("channel")
    if not isinstance(channel, dict) or channel.get("is_im") is not True or channel.get("user") != recipient:
        raise SlackDeliveryError("Slack did not confirm a private DM with the configured member")
    if channel.get("is_ext_shared") or channel.get("is_org_shared"):
        raise SlackDeliveryError("Slack returned a shared conversation")
    channel_id = channel.get("id")
    if not isinstance(channel_id, str) or not re.fullmatch(r"D[A-Z0-9]+", channel_id):
        raise SlackDeliveryError("Slack did not return a valid direct conversation ID")

    call_slack("chat.postMessage", {
        "channel": channel_id,
        "text": message,
        "mrkdwn": False,
        "unfurl_links": False,
        "unfurl_media": False,
    })


def next_workday(day):
    target = day + timedelta(days=1)
    while target.weekday() >= 5:
        target += timedelta(days=1)
    return target


def format_reminder(target, names):
    label = escape(" ".join(entry_kind_names()["free"].split()), quote=False)
    return "\n".join([
        f"{label} on {format_date(target, 'l, F j, Y')}",
        *(f"• {escape(' '.join(name.split()), quote=False)}" for name in names),
    ])


def send_test_reminder(recipient, names, *, footer="Fictional team data from Scale Up Vacation Tracker."):
    message = format_reminder(next_workday(timezone.localdate()), names)
    try:
        send_dm(f"TEST · {message}\n\n{footer}", recipient=recipient)
    except SlackDeliveryError as exc:
        logger.warning("Slack test reminder delivery failed. %s", exc)
        return False
    return True


def active_slack_subscriptions():
    return SlackSubscription.objects.filter(user__is_active=True, user__pending_registration__isnull=True).filter(
        Q(enabled=True) | Q(member_id=settings.SLACK_RECIPIENT_ID, user__is_staff=True),
    )


def reminder_targets():
    subscriptions = active_slack_subscriptions().select_related("user")
    for subscription in subscriptions.order_by("pk"):
        yield subscription.member_id, subscription.user, subscription.team_overview

    primary = settings.SLACK_RECIPIENT_ID
    # Once connected, the app account's current access applies to this destination.
    if re.fullmatch(SLACK_MEMBER_ID_PATTERN, primary) and not SlackSubscription.objects.filter(member_id=primary).exists():
        yield primary, None, True


def main_admin_reminder_target():
    return next(
        (recipient for recipient, user, _ in reminder_targets()
         if recipient == settings.SLACK_RECIPIENT_ID and (user is None or user.is_staff)),
        None,
    )


def request_notice_recipients(item):
    subscriptions = active_slack_subscriptions()
    if item.status != "pending":
        return set(subscriptions.filter(user_id=item.worker_id).values_list("member_id", flat=True))
    if item.slack_test_started_by_id:
        primary = main_admin_reminder_target()
        return {primary} if primary else set()

    reviewers = subscriptions.filter(
        Q(user__is_staff=True) | Q(user__approval_roles__memberrole__user_id=item.worker_id),
    ).exclude(user_id=item.worker_id)
    recipients = set(reviewers.values_list("member_id", flat=True))
    primary = settings.SLACK_RECIPIENT_ID
    if re.fullmatch(SLACK_MEMBER_ID_PATTERN, primary) and not SlackSubscription.objects.filter(member_id=primary).exists():
        recipients.add(primary)
    return recipients


def queue_request_notices(item, site_url):
    if not settings.SLACK_BOT_TOKEN:
        return
    recipients = request_notice_recipients(item)
    if recipients:
        SlackRequestNotice.objects.bulk_create([
            SlackRequestNotice(request=item, revision=item.revision, status=item.status, recipient_id=recipient)
            for recipient in sorted(recipients)
        ], ignore_conflicts=True)
        transaction.on_commit(lambda: request_notice_worker.submit(deliver_request_notices_in_background, item.pk, site_url),
                              robust=True)


def request_notice_message(item, site_url):
    label = escape(" ".join(leave_label(item).split()), quote=False)
    start = format_date(item.start, "M j, Y")
    period = start if item.start == item.end else f"{start} – {format_date(item.end, 'M j, Y')}"
    if item.status == "pending":
        worker_name = item.worker.get_full_name() or item.worker.username
        safe_name = escape(' '.join(worker_name.split()), quote=False)
        title = (f"TEST · Sample time-off request for {safe_name}" if item.slack_test_started_by_id
                 else f"New time-off request from {safe_name}")
        route, link_label = "queue", "Review the request"
    else:
        decision = "approved" if item.status == "approved" else "declined"
        if item.slack_test_started_by_id:
            return f"TEST · Your sample time-off request was {decision}\n{label} · {period}"
        title = f"Your time-off request was {decision}"
        route, link_label = "mine", "View your request"
    link = urljoin(site_url, reverse(route) + f"#request-{item.pk}")
    return f"{title}\n{label} · {period}\n\n{link_label} {link}"


def deliver_request_notices(site_url, *, request_id=None):
    pending = SlackRequestNotice.objects.filter(completed_at__isnull=True).order_by("pk")
    if request_id is not None:
        pending = pending.filter(request_id=request_id)
    delivered = True
    for notice_id, item_id in list(pending.values_list("pk", "request_id")):
        try:
            with transaction.atomic():
                # Lock the request first, as decision, undo and delete do.
                item = LeaveRequest.objects.select_for_update(of=("self",)).select_related("worker").filter(pk=item_id).first()
                notice = pending.select_for_update().filter(pk=notice_id).first()
                if item is None or notice is None:
                    continue
                if (notice.status == item.status and notice.revision == item.revision
                        and notice.recipient_id in request_notice_recipients(item)):
                    send_dm(request_notice_message(item, site_url), recipient=notice.recipient_id)
                    notice.sent_at = timezone.now()
                notice.completed_at = timezone.now()
                notice.save(update_fields=["completed_at", "sent_at"])
        except SlackDeliveryError as exc:
            logger.warning("Slack request notice delivery failed. %s", exc)
            delivered = False
    return delivered


def deliver_request_notices_in_background(request_id, site_url):
    try:
        deliver_request_notices(site_url, request_id=request_id)
    except Exception:
        logger.exception("Could not process queued Slack request notices.")
    finally:
        connections.close_all()


def send_next_workday_reminders(request):
    today = timezone.localdate()
    if today.weekday() >= 5:
        return True

    target = next_workday(today)
    entries = (
        Day.objects.filter(date=target, kind__in=("free", "vacation"), worker__is_active=True)
        .filter(Q(source__isnull=True) | Q(source__status="approved"))
        .select_related("worker")
        .order_by("worker__first_name", "worker__last_name", "worker__username")
    )
    calendar_url = request.build_absolute_uri(reverse("calendar", query={"dan": target.isoformat()}))
    all_delivered = True
    for recipient, user, team_overview in reminder_targets():
        # Historic rows without a recipient belong to the original configured destination.
        if recipient == settings.SLACK_RECIPIENT_ID and SlackReminderDelivery.objects.filter(
            absence_date=target, recipient_id="",
        ).exists():
            continue
        visible_entries = entries
        if user is not None and not user.is_staff:
            role_ids = list(user.approval_roles.values_list("pk", flat=True))
            if role_ids:
                visible_entries = entries.filter(worker__job__role_id__in=role_ids)
            elif not team_overview:
                # Losing an approval role cannot silently widen an existing subscription.
                continue
        rows = list(visible_entries)
        if not rows:
            continue
        try:
            with transaction.atomic():
                delivery, _ = SlackReminderDelivery.objects.select_for_update().get_or_create(
                    absence_date=target, recipient_id=recipient, defaults={"notified_worker_ids": []},
                )
                # Older deliveries contain no per-member history and already covered the date.
                if delivery.notified_worker_ids is None:
                    continue
                notified = set(delivery.notified_worker_ids)
                new_rows = [row for row in rows if row.worker_id not in notified]
                if not new_rows:
                    continue
                names = [row.worker.get_full_name() or row.worker.username for row in new_rows]
                message = f"{format_reminder(target, names)}\n\nOpen the team calendar {calendar_url}"
                send_dm(message, recipient=recipient)
                delivery.notified_worker_ids = sorted(notified | {row.worker_id for row in new_rows})
                delivery.save(update_fields=["notified_worker_ids"])
        except SlackDeliveryError as exc:
            # Successful recipients keep their delivery records when the scheduler retries.
            logger.warning("Slack reminder delivery failed. %s", exc)
            all_delivered = False
    return all_delivered


@csrf_exempt
@require_POST
@never_cache
def reminder(request, sample=None):
    key = settings.SLACK_REMINDER_KEY
    if not key or not constant_time_compare(request.headers.get("Authorization", ""), f"Bearer {key}"):
        return HttpResponse(status=403)
    if not settings.SLACK_BOT_TOKEN:
        return HttpResponse(status=409)
    if not sample:
        reminders_delivered = send_next_workday_reminders(request)
        requests_delivered = deliver_request_notices(request.build_absolute_uri("/"))
        return HttpResponse(status=204 if reminders_delivered and requests_delivered else 502)
    if not re.fullmatch(SLACK_MEMBER_ID_PATTERN, settings.SLACK_RECIPIENT_ID):
        return HttpResponse(status=409)
    names = CROWDED_SAMPLE_NAMES if sample == "group" else ("Sample team member",)
    return HttpResponse(status=204 if send_test_reminder(settings.SLACK_RECIPIENT_ID, names) else 502)
