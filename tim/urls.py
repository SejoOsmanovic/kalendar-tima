from django.contrib.auth.views import LoginView, LogoutView
from django.urls import path
from . import views
from . import google_login, holidays, slack_preferences, slack_reminders
from .forms import TeamLogin

urlpatterns = [
    path("integrations/slack/reminder/", slack_reminders.reminder, name="slack_reminder"),
    path("integrations/slack/reminder/test/", slack_reminders.reminder, {"sample": "single"}, name="slack_reminder_test"),
    path("integrations/slack/reminder/test/group/", slack_reminders.reminder, {"sample": "group"}, name="slack_reminder_test_group"),
    path("balances/", views.leave_balance, name="my_balance"),
    path("tim/<int:pk>/balances/", views.leave_balance, name="member_balance"),
    path("auth/google/verify/", google_login.verify, name="google_verify"),
    path("auth/google/return/", google_login.google_return, name="google_return"),
    path("auth/google/register/", google_login.register, name="google_register"),
    path("preferences/", views.preferences, name="preferences"),
    path("preferences/slack/", slack_preferences.preferences, name="slack_preferences"),
    path("", views.calendar_view, name="calendar"),
    path("prijava/", LoginView.as_view(template_name="login.html", authentication_form=TeamLogin), name="login"),
    path("registracija/", views.register, name="register"),
    path("tim/<int:pk>/odobri/", views.approve_member, name="approve_member"),
    path("odjava/", LogoutView.as_view(), name="logout"),
    path("trazi/", views.ask, name="ask"),
    path("unos/", views.entry, name="entry"),
    path("unos/vrsta/<int:pk>/boja/", views.type_color, name="type_color"),
    path("holidays/", holidays.holiday_list, name="holidays"),
    path("holidays/<int:pk>/edit/", holidays.edit_holiday, name="edit_holiday"),
    path("moji/", views.mine, name="mine"),
    path("moji/<int:pk>/procitano/", views.acknowledge, name="acknowledge"),
    path("moji/<int:pk>/povuci/", views.withdraw, name="withdraw"),
    path("zahtjevi/", views.queue, name="queue"),
    path("zahtjevi/<int:pk>/delete/", views.delete_request, name="delete_request"),
    path("zahtjevi/<int:pk>/undo/", views.undo_decision, name="undo_decision"),
    path("zahtjevi/<int:pk>/odluka/", views.decide, name="decide"),
    path("tim/", views.team, name="team"),
    path("tim/pending-count/", views.registration_count, name="registration_count"),
    path("tim/<int:pk>/slack-test/", views.send_member_slack_test, name="send_member_slack_test"),
    path("tim/<int:pk>/approval-roles/", views.approval_scope, name="approval_scope"),
    path("tim/role/", views.add_role, name="add_role"),
    path("tim/role/<int:pk>/color/", views.role_color, name="role_color"),
    path("tim/<int:pk>/rola/", views.assign_role, name="assign_role"),
    path("tim/<int:pk>/administrator/", views.promote, name="promote"),
    path("tim/<int:pk>/arhiviraj/", views.archive, name="archive"),
]
