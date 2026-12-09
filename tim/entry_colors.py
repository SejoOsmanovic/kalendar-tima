from .models import EntryKindColor, KINDS, SICK_DAY_LABEL, is_sick_day_name

DEFAULT_COLORS = {"free": "blue", "sick": "purple", "holiday": "pink", "closed": "amber"}


def builtin_entry_labels(entry_types):
    configured = dict(EntryKindColor.objects.values_list("kind", "color"))
    if "sick" not in configured:
        sick_types = [entry for entry in entry_types if is_sick_day_name(entry.name)]
        if sick_types:
            sick = next((entry for entry in sick_types if entry.name.strip().casefold() == SICK_DAY_LABEL.casefold()),
                        sick_types[0])
            configured["sick"] = sick.color

    return {
        kind: {
            "name": name,
            "color": configured.get(kind, DEFAULT_COLORS[kind]),
            "badge_class": f"custom role-{configured[kind]}" if kind in configured else kind,
        }
        for kind, name in KINDS
    }


def day_badge(day, builtin_labels):
    kind = "free" if day.kind == "vacation" else day.kind
    return builtin_labels[kind]["badge_class"] if kind in builtin_labels else day.badge_class
