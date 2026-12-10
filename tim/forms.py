import re
from datetime import datetime

from django import forms
from django.contrib.auth.forms import AuthenticationForm
from django.contrib.auth.models import User
from django.db.models import Q
from .balances import covers_pto
from .entry_colors import entry_kind_names
from .models import KINDS, LEAVE, JobRole, EntryType, DatePreference, is_sick_day_name


DATE_FORMATS = ("%d.%m.%Y.", "%d.%m.%Y")
PAY_STATUS_CHOICES = [("", "Unspecified"), ("true", "PTO (paid)"), ("false", "Unpaid")]
MEMBER_SCOPE_CHOICES = [("all", "All active team members"), ("selected", "Selected members")]


def date_input_formats(style):
    return ("%m/%d/%Y", *DATE_FORMATS) if style == "us" else DATE_FORMATS


class DateSettings(forms.Form):
    style = forms.ChoiceField(label="Date format", choices=DatePreference.FORMATS)


class AppearanceSettings(forms.Form):
    name = forms.CharField(max_length=60, required=False)
    color = forms.ChoiceField(choices=JobRole.COLORS)

    def clean_name(self):
        name = self.cleaned_data["name"]
        if "name" in self.data and not name:
            raise forms.ValidationError("Enter a name.")
        return name or None


class AllowanceSettings(forms.Form):
    year = forms.IntegerField(min_value=2000, max_value=9998)
    days_off = forms.IntegerField(label="Days off", min_value=0, max_value=366, initial=5)
    sick_days = forms.IntegerField(label="Sick days", min_value=0, max_value=366, initial=5)
    holidays = forms.IntegerField(label="Holidays", min_value=0, max_value=366, initial=0)

    def __init__(self, *args, category=None, **kwargs):
        super().__init__(*args, **kwargs)
        if category is not None:
            self.fields = {key: self.fields[key] for key in ("year", category)}


class Period(forms.Form):
    kind = forms.ChoiceField(label="Leave type", choices=LEAVE)
    start = forms.DateField(label="From", input_formats=DATE_FORMATS, widget=forms.TextInput(attrs={"placeholder": "DD.MM.YYYY."}))
    end = forms.DateField(label="To", required=False, input_formats=DATE_FORMATS, help_text="Leave blank for a single day.", widget=forms.TextInput(attrs={"placeholder": "DD.MM.YYYY."}))

    def __init__(self, *args, date_style="us", **kwargs):
        super().__init__(*args, **kwargs)
        names = entry_kind_names(active_only=True)
        kind_field = self.fields["kind"]
        kind_field.choices = [(kind, names[kind]) for kind, _ in kind_field.choices if kind in names]
        month_first = date_style == "us"
        formats = date_input_formats(date_style)
        for key in ("start", "end"):
            field = self.fields[key]
            field.input_formats = formats
            field.widget.attrs["placeholder"] = "MM/DD/YYYY" if month_first else "DD.MM.YYYY."
            raw = self.initial.get(key)
            if raw:
                for fmt in ("%Y-%m-%d", "%m/%d/%Y", *DATE_FORMATS):
                    try:
                        self.initial[key] = datetime.strptime(raw, fmt).strftime(formats[0])
                        break
                    except ValueError:
                        continue

    def clean(self):
        data = super().clean()
        start = data.get("start")
        end = data["end"] = data.get("end") or start
        if start and end and (end < start or (end - start).days > 365):
            raise forms.ValidationError("Choose a period between 1 and 366 days.")
        return data


class Ask(Period):
    requested_pto = forms.BooleanField(label="PTO (paid time off)", required=False)
    note = forms.CharField(label="Note", required=False, max_length=2000, widget=forms.Textarea(attrs={"rows": 3}))

    def set_pto_default(self, remaining, year):
        choices = dict(self.fields["kind"].choices)
        kind = self.initial.get("kind")
        if kind not in choices:
            kind = next(iter(choices), None)
        try:
            start = self.fields["start"].to_python(self.initial.get("start"))
        except forms.ValidationError:
            available = False
        else:
            available = covers_pto(remaining, kind, start) if start else remaining.get(year, {}).get(kind, 0) > 0
        self.initial["requested_pto"] = available
        self.fields["requested_pto"].widget.attrs["disabled"] = not available


class People(forms.ModelMultipleChoiceField):
    def label_from_instance(self, obj):
        return f"{obj.get_full_name() or obj.username} ({obj.username})"


class Entry(Period):
    field_order = ["kind", "holiday_name", "is_paid", "start", "end", "scope", "workers"]
    is_paid = forms.BooleanField(
        label="PTO (paid time off)", required=False, help_text="Holidays default to PTO. Clear the box for an unpaid entry.",
    )
    holiday_name = forms.CharField(label="Holiday name (optional)", max_length=100, required=False)
    kind = forms.ChoiceField(label="Entry type", choices=KINDS)
    scope = forms.ChoiceField(label="Applies to", choices=MEMBER_SCOPE_CHOICES)
    workers = People(label="Selected members", queryset=User.objects.filter(is_active=True).order_by("first_name", "username"), required=False, widget=forms.CheckboxSelectMultiple)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        active_types = EntryType.objects.filter(archived=False).values_list("pk", "name")
        self.fields["kind"].choices += [(f"custom-{pk}", name) for pk, name in active_types if not is_sick_day_name(name)]
        if not self.is_bound:
            choices = dict(self.fields["kind"].choices)
            kind = self.initial.get("kind")
            if kind not in choices:
                kind = next(iter(choices), None)
            self.initial.setdefault("is_paid", kind == "holiday")

    def clean(self):
        data = super().clean()
        if data.get("scope") == "selected" and not data.get("workers"):
            self.add_error("workers", "Select at least one team member.")
        if data.get("kind") == "holiday" and "is_paid" not in self.data:
            data["is_paid"] = True
        return data


class HolidayEdit(Entry):
    is_paid = forms.ChoiceField(
        label="Pay status",
        choices=[("keep", "Keep individual pay statuses"), *PAY_STATUS_CHOICES],
        help_text="New members get PTO when existing pay statuses are kept.",
        required=False,
    )

    def __init__(self, *args, member_ids, individual=False, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields = {key: self.fields[key] for key in ("start", "holiday_name", "is_paid", "workers")}
        self.fields["start"].label = "Date"
        workers = self.fields["workers"]
        workers.label = "Team members"
        workers.required = True
        eligible = Q(pk__in=member_ids)
        if not individual:
            eligible |= Q(is_active=True, pending_registration__isnull=True)
        workers.queryset = User.objects.filter(eligible).order_by("first_name", "username")
        workers.disabled = individual


class CalendarEntryEdit(forms.Form):
    date = forms.DateField(label="Date", widget=forms.DateInput)
    is_paid = forms.TypedChoiceField(
        label="Pay status", choices=PAY_STATUS_CHOICES, coerce=lambda value: value == "true",
        empty_value=None, required=False,
    )

    def __init__(self, *args, date_style="us", approved=False, **kwargs):
        super().__init__(*args, **kwargs)
        dates = self.fields["date"]
        formats = date_input_formats(date_style)
        dates.input_formats = formats
        dates.widget.format = formats[0]
        dates.disabled = approved


class BulkHolidayForm(forms.Form):
    year = forms.IntegerField(min_value=1, max_value=9999)
    holidays = forms.CharField(
        label="Holiday dates and names",
        widget=forms.Textarea(attrs={"rows": 8}),
        strip=False,
        help_text="Enter one date per line. Separate the date and optional name with a comma or a tab. "
                  "Use YYYY-MM-DD or your preferred date format.",
    )
    scope = forms.ChoiceField(label="Applies to", choices=MEMBER_SCOPE_CHOICES, initial="selected")
    workers = People(
        label="Selected members",
        queryset=User.objects.filter(is_active=True, pending_registration__isnull=True).order_by("first_name", "username"),
        required=False, widget=forms.CheckboxSelectMultiple,
    )
    is_paid = forms.BooleanField(label="PTO for new entries", required=False, initial=True,
                                 help_text="Clear the box for unpaid holidays.")

    def __init__(self, *args, date_style="us", **kwargs):
        super().__init__(*args, **kwargs)
        self.date_field = forms.DateField(input_formats=("%Y-%m-%d", *date_input_formats(date_style)))
        year = str(self.initial.get("year") or "YYYY").zfill(4)
        self.fields["holidays"].widget.attrs["placeholder"] = (
            f"{year}-01-01, New Year's Day\n{year}-12-25, Christmas Day"
        )

    def clean_holidays(self):
        year = self.cleaned_data.get("year")
        name_field = Entry.base_fields["holiday_name"]
        holidays = {}
        for line_number, line in enumerate(self.cleaned_data["holidays"].splitlines(), 1):
            if not line.strip():
                continue
            date_text, *names = re.split(r"[,\t]", line, maxsplit=1)
            try:
                day = self.date_field.clean(date_text.strip())
            except forms.ValidationError:
                raise forms.ValidationError(f"Enter a valid date on line {line_number}.") from None
            if year is not None and day.year != year:
                raise forms.ValidationError(f"Enter a date in {year} on line {line_number}.")
            if day in holidays:
                raise forms.ValidationError(f"The date on line {line_number} appears twice. Use one holiday per date.")
            try:
                holidays[day] = name_field.clean(names[0] if names else "")
            except forms.ValidationError as exc:
                raise forms.ValidationError(f"Line {line_number} has an invalid holiday name. {exc.messages[0]}") from None
        if not holidays:
            raise forms.ValidationError("Enter at least one holiday date.")
        return holidays

    def clean(self):
        data = super().clean()
        if data.get("scope") == "selected" and "workers" in data and not data["workers"]:
            self.add_error("workers", "Select at least one team member.")
        return data

    def clean_is_paid(self):
        return self.cleaned_data["is_paid"] if "is_paid" in self.data else True


class RoleSelection(forms.Form):
    job_role = forms.ModelChoiceField(label="Job role", queryset=JobRole.objects.all(), empty_label="Select a role")


class ApprovalScope(forms.Form):
    roles = forms.ModelMultipleChoiceField(queryset=JobRole.objects.all(), required=False)


class Member(RoleSelection):
    name = forms.CharField(label="Full name", max_length=150)
    username = forms.RegexField(label="Username", regex=r"^[\w.@+-]+$", max_length=150)
    password = forms.CharField(label="Password", min_length=12, max_length=128, widget=forms.PasswordInput)
    role = forms.ChoiceField(label="Access level", choices=[("worker", "Team member"), ("admin", "Administrator")])


class Registration(RoleSelection):
    name = forms.CharField(label="Full name", max_length=150)
    email = forms.EmailField(label="Email", max_length=150)
    password = forms.CharField(label="Password", min_length=12, max_length=128, strip=False,
                               help_text="Use at least 12 characters.", widget=forms.PasswordInput)

    def clean_email(self):
        email = self.cleaned_data["email"].lower()
        if User.objects.filter(username__iexact=email).exists():
            raise forms.ValidationError("This email address is already in use.")
        return email


class GoogleRegistration(RoleSelection):
    first_name = forms.CharField(label="First name", max_length=150)
    last_name = forms.CharField(label="Last name", max_length=150)
    field_order = ["first_name", "last_name", "job_role"]


class TeamLogin(AuthenticationForm):
    def clean_username(self):
        username = self.cleaned_data["username"]
        if "@" in username and username != username.lower() and not User.objects.filter(username=username).exists():
            return username.lower()
        return username
