from collections import defaultdict
from dataclasses import dataclass

from .meetings import MeetingOccurrence, parse_timestamp
from .zoom_csv_import import parse_zoom_display_name
from .owner_catalog import (
    AMBIGUOUS_OWNER, DEVICE_PREFIX, UNIT_LABEL, UNIT_TOKEN, Owner, OwnerCatalog, normalize_name, unit_key,
)


@dataclass
class AttendanceRow:
    raw: dict
    name: str
    owner: Owner | None = None
    reason: str = ""
    reported_unit: str = ""
    display_name: str = ""


@dataclass
class AttendanceReport:
    meeting: MeetingOccurrence
    rows: list[AttendanceRow]
    confirmed: list[Owner]
    pending: list[tuple[str, str]]
    summary: dict
    presence_seconds: dict[Owner, int]
    company_code: str = ""
    company_name: str = ""
    company_details: tuple[str, ...] = ()
    source: str = "zoom_api"
    company_status: str = ""


def presence_identity(raw: dict, index: int) -> tuple[str, str | int]:
    for key in ("participant_user_id", "registrant_id"):
        value = raw.get(key)
        if isinstance(value, str) and value.strip():
            return key, value.strip()
    return "row", index


def presence_name_priority(row: AttendanceRow) -> tuple[bool, bool, bool]:
    name = row.display_name or row.name.strip()
    label = normalize_name(UNIT_TOKEN.sub("", UNIT_LABEL.sub("", name))).strip(" :–—-.,")
    personal_name = bool(label) and DEVICE_PREFIX.fullmatch(label) is None
    return bool(row.reported_unit and row.display_name), personal_name, bool(row.reported_unit or name)


def split_presence_entries(report: AttendanceReport) -> tuple[set[Owner], list[tuple[str, str]]]:
    groups = defaultdict(list)
    for index, row in enumerate(report.rows):
        if row.raw.get("status") == "in_meeting":
            groups[presence_identity(row.raw, index)].append(row)

    owners = set()
    entries = []
    unmatched = defaultdict(list)
    for identity, group in groups.items():
        owner = group[0].owner
        if owner:
            owners.add(owner)
            continue
        row = max(group, key=presence_name_priority)
        name = row.display_name or row.name.strip() or "(Sem nome no Zoom)"
        entry = (name, row.reported_unit)
        name_key = normalize_name(row.display_name)
        if row.reported_unit and name_key and DEVICE_PREFIX.fullmatch(name_key) is None:
            unmatched[(name_key, row.reported_unit)].append((identity[0] != "row", entry))
        else:
            entries.append(entry)

    for candidates in unmatched.values():
        identified = [entry for has_id, entry in candidates if has_id]
        entries.extend(identified)
        # Sem um ID único para associar, preserve uma linha das conexões sem ID.
        if len(identified) != 1:
            anonymous = next((entry for has_id, entry in candidates if not has_id), None)
            if anonymous is not None:
                entries.append(anonymous)
    return owners, entries


def entry_sort_key(entry: tuple[str, ...]):
    name, unit = entry[:2]
    return not unit, unit, name.casefold(), name


def presence_entries(report: AttendanceReport) -> list[tuple[str, str]]:
    owners, entries = split_presence_entries(report)
    entries.extend((owner.official_name, owner.unit) for owner in owners)
    return sorted(entries, key=entry_sort_key)


def review_entries(report: AttendanceReport, catalog: OwnerCatalog) -> list[dict[str, str]]:
    owners_with_presence, unmatched = split_presence_entries(report)
    rows = [
        (owner.official_name, owner.unit, "both" if owner in owners_with_presence else "catalog")
        for owner in catalog.owners | owners_with_presence
    ]
    rows.extend((name, unit, "zoom") for name, unit in unmatched)
    return [
        {"name": name, "unit": unit, "source": source}
        for name, unit, source in sorted(rows, key=entry_sort_key)
    ]


def union_seconds(intervals) -> int:
    seconds = 0.0
    end = None
    for start, stop in sorted(set(intervals)):
        if end is None or start >= end:
            seconds += (stop - start).total_seconds()
        elif stop > end:
            seconds += (stop - end).total_seconds()
        if end is None or stop > end:
            end = stop
    return int(seconds)


def session_interval(raw):
    try:
        start = parse_timestamp(raw.get("join_time"))
        end = parse_timestamp(raw.get("leave_time"))
    except (TypeError, ValueError):
        return None
    return (start, end) if end >= start else None


def session_duration_seconds(raw):
    interval = session_interval(raw)
    if interval is not None:
        start, end = interval
        return int((end - start).total_seconds())

    duration = raw.get("duration")
    if isinstance(duration, str):
        duration = duration.strip()
        if duration.isascii() and duration.isdecimal() and len(duration) <= 12:
            duration = int(duration)
    return duration if type(duration) is int and duration >= 0 else None


def build_attendance(meeting: MeetingOccurrence, participants: list[dict], catalog: OwnerCatalog, summary: dict | None = None, *, source="zoom_api"):
    rows = []
    pending = []
    groups = defaultdict(list)
    for index, raw in enumerate(participants):
        name = str(raw.get("name") or raw.get("user_name") or "")
        row = AttendanceRow(raw, name)
        rows.append(row)
        if raw.get("status") == "in_meeting" or (source == "csv_import" and not raw.get("status") and raw.get("join_time")):
            row.reported_unit, row.display_name, ambiguous_unit = catalog.unit_hint(name)
            if source == "csv_import":
                display_name, unit = parse_zoom_display_name(name)
                if unit:
                    row.display_name, row.reported_unit, ambiguous_unit = display_name, unit, False
            if ambiguous_unit:
                row.reason = AMBIGUOUS_OWNER
            else:
                row.owner, row.reason = catalog.match(
                    row.display_name, str(raw.get("user_email") or ""), unit=row.reported_unit,
                )
            groups[presence_identity(raw, index)].append(row)
        elif raw.get("status") == "in_waiting_room":
            row.reason = "Sala de espera"
        else:
            if not raw.get("status") and raw.get("join_time"):
                row.reported_unit, row.display_name, _ = catalog.unit_hint(name)
            row.reason = "Situação de presença não informada"
            pending.append((name or "(Sem nome no Zoom)", row.reason))

    intervals = defaultdict(list)
    for group in groups.values():
        owners = {row.owner for row in group if row.owner is not None}
        units = {owner.unit for owner in owners} | {row.reported_unit for row in group if row.reported_unit}
        ambiguous = len(owners) > 1 or len(units) > 1 or any(row.reason == AMBIGUOUS_OWNER for row in group)
        if len(owners) != 1 or ambiguous:
            for row in group:
                if ambiguous:
                    row.owner, row.reason = None, "Identificação ambígua"
                    row.reported_unit, row.display_name = "", ""
                entry = (row.name or "(Sem nome no Zoom)", row.reason)
                if entry not in pending or len(group) == 1:
                    pending.append(entry)
            continue
        owner = owners.pop()
        owner_intervals = intervals[owner]
        for row in group:
            row.owner, row.reason = owner, ""
            start, end = row.raw.get("join_time"), row.raw.get("leave_time")
            if start and end:
                try:
                    join, leave = parse_timestamp(start), parse_timestamp(end)
                except (TypeError, ValueError, AttributeError):
                    continue
                if leave >= join:
                    owner_intervals.append((join, leave))

    confirmed = sorted(intervals, key=lambda owner: (owner.official_name.casefold(), owner.unit))
    return AttendanceReport(meeting, rows, confirmed, pending, summary or {}, {owner: union_seconds(intervals[owner]) for owner in confirmed}, source=source)

def merge_equal_zoom_names(groups):
    by_name = defaultdict(list)
    for group in groups:
        names = {row.name.strip() for _, row in group["rows"]}
        if len(names) == 1 and "" not in names:
            by_name[next(iter(names))].append(group)

    merged_ids = set()
    for matching in by_name.values():
        if len(matching) < 2:
            continue
        rows = [row for group in matching for _, row in group["rows"]]
        owners = {row.owner for row in rows if row.owner}
        units = {unit_key(unit) for row in rows
                 for unit in (row.reported_unit, row.owner.unit if row.owner else "") if unit}
        if len(owners) > 1 or len(units) > 1:
            continue
        first, *duplicates = matching
        for duplicate in duplicates:
            first["rows"].extend(duplicate["rows"])
            first["keys"].update(duplicate["keys"])
            merged_ids.add(duplicate["id"])
    return [group for group in groups if group["id"] not in merged_ids]


def review_groups(report: AttendanceReport, catalog: OwnerCatalog | None = None):
    groups = []
    identifiers = defaultdict(set)
    for position, row in enumerate(report.rows):
        raw = row.raw
        status = raw.get("status")
        if status == "in_waiting_room" or (status != "in_meeting" and not raw.get("join_time")):
            continue
        keys = {(field, value.strip().casefold()) for field in ("participant_user_id", "registrant_id", "user_email")
                if isinstance(value := raw.get(field), str) and value.strip()}
        identity_name = normalize_name(row.display_name or row.name)
        identity_unit = row.owner.unit if row.owner else row.reported_unit
        if report.source != "csv_import" and not keys and identity_name and identity_unit:
            keys.add(("name_unit", (identity_name, unit_key(identity_unit))))
        group_ids = set()
        for identity_field in ("participant_user_id", "registrant_id", "user_email", "name_unit"):
            group_ids = {identifier for key in keys if key[0] == identity_field
                         for identifier in identifiers.get(key, ())}
            if group_ids:
                break
        if len(group_ids) == 1:
            group = groups[next(iter(group_ids))]
            for identifier_field in ("participant_user_id", "registrant_id"):
                known = {value for field, value in group["keys"] if field == identifier_field}
                incoming = {value for field, value in keys if field == identifier_field}
                if known and incoming and known.isdisjoint(incoming):
                    group_ids.clear()
                    break
        if len(group_ids) != 1:
            group = {"id": len(groups), "keys": set(), "rows": []}
            groups.append(group)
        group["keys"].update(keys)
        group["rows"].append((position, row))
        for key in keys:
            identifiers[key].add(group["id"])

    if report.source != "csv_import":
        groups = merge_equal_zoom_names(groups)
    result = []
    for group in groups:
        ordered = sorted(group["rows"], key=lambda entry: entry[1].raw.get("join_time") or "")
        latest = ordered[-1][1]
        if report.source == "csv_import":
            latest = next((row for _, row in reversed(ordered) if parse_zoom_display_name(row.name)[1]), latest)
        owners = {row.owner for _, row in ordered if row.owner}
        owner = next(iter(owners)) if len(owners) == 1 else None
        unit = owner.unit if owner else next(
            (row.reported_unit for _, row in reversed(ordered) if row.reported_unit), "",
        )
        if report.source == "csv_import" and latest.reported_unit:
            unit = latest.reported_unit
        sessions = []
        changed = len({normalize_name(row.name) for _, row in ordered if row.name}) > 1
        for position, row in ordered:
            interval = session_interval(row.raw)
            sessions.append({
                "id": position, "name": row.name, "start": row.raw.get("join_time"),
                "end": row.raw.get("leave_time"), "duration": session_duration_seconds(row.raw),
                "status": row.raw.get("status"),
                "interval": [int(value.timestamp() * 1000) for value in interval] if interval else None,
                "label": ("Atual" if normalize_name(row.name) == normalize_name(latest.name) else "Antigo") if changed else "",
            })
        result.append({
            "id": group["id"], "name": (latest.display_name if report.source == "csv_import" else "")
            or (owner.official_name if owner else latest.display_name or latest.name or "(Sem nome no Zoom)"),
            "unit": unit,
            "verified": bool(owner or any(field != "name_unit" for field, _ in group["keys"])),
            "sessions": sessions, "suggestion": None,
            "duration": sessions[0]["duration"] if len(sessions) == 1 else None,
        })
        if catalog is not None:
            result[-1]["comparison"] = catalog.compare_name(
                latest.display_name or latest.name, unit=unit,
            )

    for group, entry in zip(groups, result):
        if group["keys"]:
            continue
        first = entry["sessions"][0]
        if not first["start"] or not first["name"]:
            continue
        candidates = []
        for previous in result:
            last = previous["sessions"][-1]
            if previous is entry or not last["end"] or not last["name"]:
                continue
            if normalize_name(first["name"]) == normalize_name(last["name"]):
                continue
            try:
                gap = (parse_timestamp(first["start"]) - parse_timestamp(last["end"])).total_seconds()
            except (ValueError, TypeError):
                continue
            if 0 <= gap <= 60:
                candidates.append(previous["id"])
        if len(candidates) == 1:
            entry["suggestion"] = candidates[0]
    return result
