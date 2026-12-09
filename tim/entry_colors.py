from .models import EntryKindColor, EntryType, KINDS, SICK_DAY_LABEL, is_sick_day_name

DEFAULT_COLORS = {"free": "blue", "sick": "purple", "holiday": "pink", "closed": "amber"}
DEFAULT_LABELS = dict(KINDS)
RESERVED_NAMES = {kind: {label.casefold()} for kind, label in KINDS}
RESERVED_NAMES["free"].update({"day off", "vacation"})
RESERVED_NAMES["sick"].add("sick days")


def entry_kind_names(*, active_only=False):
    names = DEFAULT_LABELS.copy()
    for kind, label, archived in EntryKindColor.objects.values_list("kind", "label", "archived"):
        if active_only and archived:
            names.pop(kind, None)
        elif label:
            names[kind] = label
    return names


def lock_entry_labels():
    # Serialize label changes with creation of entries or requests using those labels.
    EntryKindColor.objects.select_for_update().get_or_create(kind="free")


def entry_name_taken(name, *, own_kind=None, own_type=None):
    key = name.casefold()
    if any(key in names for kind, names in RESERVED_NAMES.items() if kind != own_kind):
        return True
    labels = EntryKindColor.objects.exclude(kind=own_kind).exclude(label="").values_list("label", flat=True)
    if any(label.strip().casefold() == key for label in labels):
        return True
    entries = EntryType.objects.exclude(pk=own_type).values_list("name", flat=True)
    return any(label.strip().casefold() == key and not (own_kind == "sick" and is_sick_day_name(label)) for label in entries)


def builtin_entry_labels(entry_types):
    settings = list(EntryKindColor.objects.all())
    configured = {item.kind: item.color for item in settings if item.color}
    names = DEFAULT_LABELS | {item.kind: item.label for item in settings if item.label}
    archived = {item.kind for item in settings if item.archived}
    if "sick" not in configured:
        sick_types = [entry for entry in entry_types if is_sick_day_name(entry.name)]
        if sick_types:
            sick = next((entry for entry in sick_types if entry.name.strip().casefold() == SICK_DAY_LABEL.casefold()),
                        sick_types[0])
            configured["sick"] = sick.color

    return {
        kind: {
            "name": names[kind],
            "color": configured.get(kind, DEFAULT_COLORS[kind]),
            "badge_class": f"custom role-{configured[kind]}" if kind in configured else kind,
            "archived": kind in archived,
        }
        for kind in DEFAULT_LABELS
    }


def day_badge(day, builtin_labels):
    kind = "free" if day.kind == "vacation" else day.kind
    return builtin_labels[kind]["badge_class"] if kind in builtin_labels else day.badge_class


def kind_name(kind, names):
    return names.get("free" if kind == "vacation" else kind)


def leave_label(item, names=None):
    return kind_name(item.kind, names if names is not None else entry_kind_names()) or item.get_kind_display()


def day_label(day, names):
    label = kind_name(day.kind, names)
    if day.kind == "holiday" and day.holiday_name:
        return f"{label} ({day.holiday_name})"
    return label or day.label
